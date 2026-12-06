"""Background tuner thread for Krevon Player Qt.

The Qt main thread runs the QML / GUI event loop and CANNOT block.
This module owns a background thread that:

  1. Watches for channel-change commands (from the API queue + the
     channel_socket file used by legacy clients)
  2. Dispatches scheduled content for standard stations to MpvItem
  3. Handles the "wait until tune-away" loop for non-scheduled
     content types

The tuner is structurally analogous to ``krevon_player.main_loop`` in
the legacy player, just split off as its own thread instead of
running in process-main. Communication with MpvItem is via direct
method calls — python-mpv is thread-safe so we don't need to
marshal through Qt signals for playback control. Render still
happens on the Qt render thread (libmpv only renders when the FBO
is bound, which is in MpvItem._MpvRenderer.render).

Phase 3 scope (this module + commits 1-4):
  - Standard scheduled content (TV / commercials / bumps)         ← commit 1
  - Channel-up / channel-down / direct-tune                       ← commit 1
  - Status socket updates (with show/episode metadata)            ← commit 2
  - OSD banner on channel change                                   ← commit 2
  - Music station + album art                                      ← commit 3
  - PPV play_and_wait (single-file with credit lifecycle)          ← commit 4

Out of scope (later phases):
  - Web channels                  (Phase 4: QWebEngineView) ← shipped
  - Game channels                 (Phase 5: embedded libretro) ← shipped
  - Guide channel                 (Phase 6: WebEngineView at master's
                                   /static/guide_frame.html) ← shipped
  - Reception filters / scramble  (deferred polish)
  - Auto-bump URLs                (deferred polish)
  - Live schedule agent           (master-side concern)

Channel types we can't handle yet just log a warning and idle on
standby until the user tunes elsewhere — same defensive pattern
the rolled-back libretro work used to avoid hot-loops.
"""
from __future__ import annotations

import datetime
import json
import logging
from collections import deque
import multiprocessing
import os
import re
import threading
import time
import urllib.parse
from queue import Empty
from typing import Optional

from krevon import listen_port
from krevon import screens as _screens
from krevon.liquid_manager import LiquidManager, ScheduleNotFound, ScheduleQueryNotInBounds
from krevon.station_manager import StationManager
from krevon.timings import MIN_1, DAYS
from krevon.player_state_store import set_channel_index
from krevon.qt import platform_compat

_log = logging.getLogger("Krevon.qt.tuner")


def _webview_ua() -> str:
    """User-Agent for the tuner's own calls to this box's API server —
    the same token-bearing one the webview sends (request_trust)."""
    from krevon import request_trust
    return request_trust.webview_user_agent()


def _standby_for(station: dict) -> str:
    """The Stand-by picture for this channel: its own ("Tuning <name>")
    when the master has made one, else its configured image, else the
    shipped runtime/standby.png (release review 2026-11-28)."""
    return _screens.resolve(station, "standby") or "runtime/standby.png"


# Tuner outcome codes — internal to the tuner thread, used to
# signal what kind of state transition occurred.
class TunerCommand:
    EXIT = "exit"
    CHANNEL_CHANGE = "channel_change"
    PLAY_FILE = "play_file"
    NONE = None


def _readable_name(file_path) -> str:
    """A file's name as a title, for when the library has no row:
    URL-decoded, no extension, underscores and dots as spaces."""
    name = os.path.splitext(
        urllib.parse.unquote(os.path.basename(str(file_path or ""))))[0]
    return " ".join(name.replace("_", " ").replace(".", " ").split())


def _now_status_socket_write(status, network_name, channel, **kwargs):
    """Mirror of update_status_socket from station_player without the
    StationPlayer-specific instance state. Best-effort write — the
    iOS Remote / web Remote consume this; a missed update isn't
    fatal."""
    obj = {
        "status": status,
        "network_name": network_name,
        "channel_number": channel,
        "timestamp": datetime.datetime.now().strftime(
            kwargs.get("timestamp_format", "%Y-%m-%dT%H:%M:%S")
        ),
    }
    for k in ("title", "duration", "file_path", "content_type",
              "show_title", "episode_title", "entry_uuid",
              "season_number", "episode_number"):
        v = kwargs.get(k)
        if v is not None:
            obj[k] = v
    try:
        socket_path = StationManager().server_conf["status_socket"]
        with open(socket_path, "w") as fp:
            fp.write(json.dumps(obj))
    except OSError as e:
        _log.warning("status socket write failed: %s", e)


class Tuner:
    """Background tuner thread. Owns the channel-change loop and
    drives the MpvItem on the GUI thread.

    Parameters
    ----------
    mpv_item     The MpvItem singleton (the QML element). Tuner
                 calls .play() / .stop() / .send_command() on it.
    api_queue    multiprocessing.Queue from the spawned API server.
                 Channel-change commands arrive here.
    on_quit      Callable invoked when the tuner has decided to
                 shut down (e.g. user issued exit command). The
                 entry-point uses this to call QGuiApplication.quit
                 from the GUI thread.
    """

    def __init__(self, mpv_item, api_queue: Optional[multiprocessing.Queue],
                 on_quit, web_bridge=None, libretro_item=None,
                 transition_bridge=None) -> None:
        self._mpv = mpv_item
        self._api_q = api_queue
        self._on_quit = on_quit
        # WebViewBridge — owns the QML WebEngineView reference and
        # exposes thread-safe Qt signals for URL set / visibility /
        # JS injection. May be None if QML scene didn't expose the
        # webView object.
        self._web_bridge = web_bridge
        # LibretroItem — Phase 5 game-channel renderer. May be None
        # if QML scene didn't expose libretroItem.
        self._libretro_item = libretro_item
        # TransitionBridge — drives the channel-change black-flash
        # overlay. May be None on scenes that don't expose it.
        self._transition_bridge = transition_bridge
        # Active LibretroCore for the currently-tuned emulator
        # channel (None when not on an emulator channel).
        self._libretro_core = None
        # FIFO of forwarded keystrokes for the active web channel.
        # Was a single slot — a fast run of remote presses overwrote
        # the pending key and dropped inputs (a Linux player session,
        # 2026-09-26). Bounded so a wedged page can't grow it forever.
        self._pending_web_keys: deque = deque(maxlen=16)
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        # Pending channel-change command from the input check loop.
        # Plain tuple (mode, channel|None) where mode is "up", "down",
        # or "direct".
        self._pending_lock = threading.Lock()
        self._pending: Optional[tuple] = None
        # Net relative channel delta (accumulated up/down presses).
        # The single-slot _pending COALESCED rapid up/down presses
        # (dropping all but the last), so fast channel-surfing undershot
        # the target AND fired a slow network mpv load per intermediate
        # press — leaving a previous station's content on screen until you
        # slowed down. Accumulate the net delta so no press is lost.
        # (2026-06-15 bug report: changing channels quickly left a previous
        # station's content on screen until the presses slowed down.)
        self._pending_rel = 0
        # OK pressed during the "Up Next" countdown card → skip the wait
        # and play the next episode immediately. Set by _drain_api_queue
        # on the up_next_now command, consumed by _up_next_countdown.
        self._up_next_skip = False
        # Channel-surf settle: after applying a change, wait briefly for
        # more presses so a burst collapses into ONE tune to the final
        # channel instead of loading every intermediate. ~180ms is below
        # the perceptible-lag threshold for a single press.
        self._surf_settle_secs = 0.18
        # Channels that already warned about an empty/missing schedule —
        # the bounded idle retries every 45s, and re-warning each probe
        # would spam the log. WARNING once per outage, debug after.
        self._idle_warned: set = set()

    # ---------------- lifecycle ----------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_forever, name="Krevon-Qt-Tuner", daemon=True,
        )
        self._thread.start()

    # An "exit" command (the remote's Stop, the Windows updater closing
    # the player) can be read by any of the tuner's wait loops; most of
    # them only stop the tuner. Remembered here so the app is told to quit
    # however the loop ended (2026-12-03: an update had to force-close a
    # player on an off-air channel after 60 s).
    _exit_requested = False
    _quit_sent = False

    def _quit_app(self) -> None:
        if self._quit_sent:
            return
        self._quit_sent = True
        _log.info("Exit command received; signalling app quit")
        try:
            self._on_quit()
        except Exception as e:
            _log.warning("on_quit raised: %s", e)

    def _run_forever(self) -> None:
        """Crash containment for the tuner thread. The tuner IS the TV:
        an uncaught exception anywhere in the loop used to kill this
        daemon thread silently, freezing the last frame with a dead
        remote until someone restarted the service. Restart the loop
        instead — state recovers cleanly (_run re-reads the persisted
        channel index and re-clamps it against the station list)."""
        try:
            while not self._stop_event.is_set():
                try:
                    self._run()
                    return    # clean exit (stop event / no stations / exit cmd)
                except Exception:
                    _log.exception(
                        "tuner loop crashed — restarting in 3s (the TV must "
                        "never stay frozen on a dead thread)")
                    if self._stop_event.wait(3.0):
                        return
        finally:
            if self._exit_requested:
                self._quit_app()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    # ---------------- input plumbing ----------------

    def _drain_api_queue(self) -> Optional[str]:
        """Pull one command off the API queue if available. Returns
        a string command name like 'guide' / 'exit' / 'reload_data',
        or None when nothing's waiting. Channel-change commands
        update the pending slot directly + return None."""
        if not self._api_q:
            return None
        try:
            msg = self._api_q.get(block=False)
        except Empty:
            return None
        cmd = msg.get("command")
        if cmd == "exit":
            self._exit_requested = True
            return "exit"
        if cmd == "stop":
            # The remote's Stop: like a channel change it wakes whatever
            # the tuner is waiting on; the main loop then stops playback.
            with self._pending_lock:
                self._pending = ("stop", None)
                self._pending_rel = 0
            return None
        if cmd == "guide":
            try:
                ch = int(StationManager().guide_config["channel_number"])
                with self._pending_lock:
                    self._pending = ("direct", ch)
            except Exception as e:
                _log.warning("guide command: cannot resolve guide channel: %s", e)
            return None
        if cmd == "reload_data":
            # Off-thread: _reload_stations takes >12s on a slow Linux
            # player, and it used to run INLINE on the tuner thread — every
            # post-sync reload left the remote dead for that long.
            # Single-flight: a reload still running absorbs the new
            # request (sync sends one per landed sync; the next sync
            # re-fires anyway). Station-list swaps are atomic attribute
            # assignments, and the tuner loop re-clamps channel_index
            # against the live list each iteration.
            t = getattr(self, "_reload_thread", None)
            if t is not None and t.is_alive():
                _log.info("reload_data: previous reload still running — skipped")
                return None

            def _reload():
                try:
                    StationManager()._reload_stations()
                    LiquidManager().reload_schedules()
                    _log.info("reload_data: stations + schedules reloaded")
                except Exception as e:
                    _log.warning("reload_data raised: %s", e)

            self._reload_thread = threading.Thread(
                target=_reload, name="Krevon-ReloadData", daemon=True)
            self._reload_thread.start()
            return None
        if cmd == "play_file":
            file_path = msg.get("file_path")
            content_type = msg.get("content_type")
            sidecar_subs = msg.get("sidecar_subs") or []
            # Optional resume + watch-progress context (TV Shows native
            # playback, and PPV rentals since 2026-10-10). An older PPV
            # page omits these — the extras values are just None.
            extras = {
                "entry_uuid": msg.get("entry_uuid"),
                "resume_seconds": msg.get("resume_seconds"),
                "user_id": msg.get("user_id"),
                "duration_seconds": msg.get("duration_seconds"),
                "db_path": msg.get("db_path"),
            }
            with self._pending_lock:
                # PLAY_FILE is special — surfaced as a synthetic
                # tune target. Phase 4 handles PPV play_and_wait
                # path (the main consumer of play_file). sidecar_subs
                # carries any matching .srt / .vtt URLs the route
                # discovered (master /media/subs result) so we can
                # sub-add them after loadfile.
                self._pending = (
                    "play_file",
                    (file_path, content_type, sidecar_subs, extras),
                )
            return None
        # Web-key forwarding (iOS Remote / web Remote pressing keys
        # while a web channel is active). Stash on the instance so
        # the web-station blocking loop dispatches it via JS.
        if cmd == "web_key":
            key = msg.get("key", "")
            if not key:
                return None
            # The "your server has an update" card (Guide / Settings,
            # krevon/qt/server_notice.py) has the remote while it is up:
            # OK or Back dismisses it, and no key reaches what is under it.
            try:
                from krevon.qt.server_notice import ServerNotice
                _notice = ServerNotice.shared()
                if _notice.visible:
                    if key in ("Enter", "Escape"):
                        _notice.dismiss()
                    return None
            except Exception as e:  # noqa: BLE001
                _log.debug("server notice key check failed: %s", e)
            # L2: when the Settings overlay is up, the U2 d-pad /
            # OK / Back drive it instead of leaking to the web
            # channel underneath. Single arbiter in the GUI process
            # (same place L1 flips SettingsState) — no Sofabaton
            # remap, no conditional routes.
            try:
                from krevon.qt.settings_state import SettingsState
                _ss = SettingsState.shared()
                if _ss.visible:
                    snap = _ss.snapshot()
                    if snap["kb_active"]:
                        # L3b-2: the d-pad drives the on-screen QWERTY
                        # keyboard. Arrows move the 2D cursor, OK
                        # presses the focused key (Cancel/Done are
                        # keys on the grid), Back/Esc cancels.
                        if key == "ArrowUp":
                            _ss.kb_move(0, -1)
                        elif key == "ArrowDown":
                            _ss.kb_move(0, 1)
                        elif key == "ArrowLeft":
                            _ss.kb_move(-1, 0)
                        elif key == "ArrowRight":
                            _ss.kb_move(1, 0)
                        elif key == "Enter":
                            _ss.kb_press()
                        elif key == "Escape":
                            _ss.cancel_keyboard()
                        _ss.notify_changed()
                        return None
                    if snap["pin_entry_active"]:
                        # L3a-2 Part B: the d-pad drives the on-screen
                        # numeric keypad (channel-lock PIN gate). 2D
                        # cursor + OK; Back/Esc (or Left at column 0)
                        # cancels back to the rail (does NOT unlock).
                        kp_col = snap["keypad_index"] % 3
                        if key == "ArrowUp":
                            _ss.keypad_move(0, -1)
                        elif key == "ArrowDown":
                            _ss.keypad_move(0, 1)
                        elif key == "ArrowLeft":
                            if kp_col == 0:
                                _ss.cancel_pin_entry()
                            else:
                                _ss.keypad_move(-1, 0)
                        elif key == "ArrowRight":
                            _ss.keypad_move(1, 0)
                        elif key == "Enter":
                            _ss.keypad_press()
                        elif key == "Escape":
                            _ss.cancel_pin_entry()
                        _ss.notify_changed()
                        return None
                    if key == "ArrowUp":
                        _ss.move_focus(-1)
                    elif key == "ArrowDown":
                        _ss.move_focus(1)
                    elif key == "ArrowLeft":
                        _ss.exit_content()
                    elif key == "ArrowRight":
                        _ss.enter_content()
                    elif key == "Enter":
                        _ss.activate()
                    elif key == "Escape":
                        _ss.dismiss()
                    # Any d-pad/OK/Back is consumed by the overlay;
                    # never falls through to the web view.
                    _ss.notify_changed()
                    return None
            except Exception as e:  # noqa: BLE001
                _log.debug("settings nav intercept skipped: %s", e)
            # Back/Escape with no overlay up also dismisses the
            # cross-channel severe-weather banner (idempotent + a
            # harmless no-op when no alert is showing). Fire-and-
            # forget to the local API; Escape still falls through to
            # the web view as before.
            if key == "Escape":
                try:
                    import threading as _th
                    import requests as _rq

                    def _dismiss_wx():
                        try:
                            try:
                                from krevon.station_manager import StationManager as _SM_wx
                                _wx_port = listen_port.port(_SM_wx().server_conf)
                            except Exception:
                                _wx_port = listen_port.port()
                            _rq.post(f"http://127.0.0.1:{_wx_port}"
                                     "/player/weather-alert/dismiss",
                                     timeout=2)
                        except Exception:  # noqa: BLE001
                            pass
                    _th.Thread(target=_dismiss_wx, daemon=True).start()
                except Exception:  # noqa: BLE001
                    pass
            self._pending_web_keys.append(key)
            return None
        # On-TV Settings overlay (Linux L1). The API runs in a
        # separate process, so it can't flip the GUI-side
        # SettingsState directly — it enqueues this command and the
        # tuner (GUI-process thread, same process as SettingsBridge)
        # flips the shared singleton here, then notify_changed() wakes
        # the bridge so the overlay opens/closes on the keystroke (the
        # 250ms timer is now only an async backstop).
        if cmd in ("settings_toggle", "settings_dismiss"):
            try:
                from krevon.qt.settings_state import SettingsState
                _ss = SettingsState.shared()
                if cmd == "settings_toggle":
                    _ss.toggle()
                else:
                    _ss.dismiss()
                from krevon.qt.server_notice import ServerNotice
                if _ss.visible:
                    ServerNotice.shared().show("settings")
                else:
                    ServerNotice.shared().hide("settings")
                _ss.notify_changed()
            except Exception as e:  # noqa: BLE001
                _log.warning("settings overlay cmd %s failed: %s", cmd, e)
            return None
        # OK pressed during the "Up Next" countdown card. The API server
        # (separate process) can't reach the GUI-side countdown loop, so
        # it enqueues this; the loop polls _up_next_skip and plays the
        # next episode immediately instead of waiting out the countdown.
        if cmd == "up_next_now":
            self._up_next_skip = True
            return None
        return None

    def _drain_channel_socket(self) -> None:
        """The legacy channel.socket file is a poll-by-write contract:
        anything writes a JSON command into it; we read + clear it.
        Used by some on-box clients that don't have an HTTP API path."""
        try:
            socket_path = StationManager().server_conf["channel_socket"]
            with open(socket_path, "r") as fp:
                contents = fp.read()
            if not contents:
                return
            with open(socket_path, "w"):
                pass  # truncate
        except OSError:
            return
        try:
            payload = json.loads(contents)
        except (ValueError, TypeError):
            return
        cmd = payload.get("command")
        ch = payload.get("channel")
        # L2: don't change channel behind a visible Settings overlay.
        # The hidden-channel tune-block already guards `direct`; this
        # also swallows up/down so a stray channel button doesn't
        # tune underneath the panel.
        try:
            from krevon.qt.settings_state import SettingsState
            if SettingsState.shared().visible and cmd in ("direct", "up", "down"):
                return
        except Exception:
            pass
        with self._pending_lock:
            if cmd == "direct" and ch is not None:
                self._pending = ("direct", int(ch))
                self._pending_rel = 0  # explicit tune cancels accumulated surf
            elif cmd == "up":
                self._pending_rel += 1
            elif cmd == "down":
                self._pending_rel -= 1

    def _take_pending(self) -> Optional[tuple]:
        with self._pending_lock:
            p = self._pending
            rel = self._pending_rel
            self._pending = None
            self._pending_rel = 0
        # An explicit direct/play_file target wins; otherwise hand back the
        # net accumulated up/down delta as a single ("rel", N) jump so a
        # burst lands directly on the target channel.
        if p is not None:
            return p
        if rel != 0:
            return ("rel", rel)
        return None

    # ---------------- main run loop ----------------

    _FIRST_SYNC_FAST_S = 90

    def _wait_for_first_stations(self, manager) -> bool:
        """Poll until the station list is non-empty. True once stations
        are there; False when the tuner is stopping (stop event or an exit
        command). Commands that arrive meanwhile are taken as usual (a
        channel request stays pending for the main loop)."""
        waited = 0
        told = False
        while not manager.stations:
            if self._drain_api_queue() == "exit":
                self._quit_app()
                return False
            step = 1 if waited < self._FIRST_SYNC_FAST_S else 5
            if self._stop_event.wait(step):
                return False
            waited += step
            try:
                manager._reload_stations()  # picks up stations from the synced DB
            except Exception as e:  # noqa: BLE001
                _log.debug("station reload while waiting raised: %s", e)
            if (not manager.stations and not told
                    and waited >= self._FIRST_SYNC_FAST_S):
                told = True
                _log.info("Still no stations after %ds — still waiting for the "
                          "first sync", waited)
        _log.info("Stations now available after %ds wait", waited)
        return True

    def _run(self) -> None:
        manager = StationManager()
        liquid = LiquidManager()
        is_player = manager.server_conf.get("role") == "player"

        # Refresh adult-gated channel list on tuner startup so the
        # pre-dispatch intercept knows which channels need PIN. Best-
        # effort; failure leaves the cache empty (gate inactive).
        # The gated-channel list from the master. With a list this TV kept
        # from before, start on it and refresh in the background: the
        # refresh is a network call, and once it held the first picture up
        # for 2.5 minutes while the master was busy (Windows, 2026-11-29).
        # A TV with no list yet still waits for it — starting without one
        # would leave the adult channels open.
        try:
            from krevon.qt.adult_gate import AdultPinGate as _APG
            master_url = (manager.server_conf.get("master_url") or "").strip()
            gate = _APG.shared()
            if gate.has_list():
                threading.Thread(
                    target=gate.refresh_gated_channels, args=(master_url,),
                    name="Krevon-AdultGateRefresh", daemon=True).start()
            else:
                gate.refresh_gated_channels(master_url)
        except Exception as e:
            _log.warning("adult gate startup refresh failed: %s", e)

        if not manager.stations:
            # Fresh install — sync hasn't pulled stations yet. Wait
            # for a sync to land + StationManager to reload before
            # the tuner loop starts trying to play anything. The
            # SyncAgent runs in the API process; it does an initial
            # sync within 30s of boot, but a big first sync over a slow
            # link can take far longer. Keep waiting however long it
            # takes: returning here ended the tuner for good (its
            # restart wrapper treats a return as a clean exit) and every
            # later command went to a dead tuner. Every second for the
            # first 90 s, then every 5 s.
            _log.warning("No stations in catalog — waiting for the first sync...")
            if not self._wait_for_first_stations(manager):
                return

        # Pick starting channel — saved last channel or 0.
        from krevon.player_state_store import get_channel_index
        channel_index = (
            get_channel_index(default=0)
            if manager.server_conf.get("recall_last_channel", True)
            else 0
        )
        # Recall by channel NUMBER when we have one — the index shifts
        # whenever a channel is added or removed.
        if manager.server_conf.get("recall_last_channel", True):
            try:
                from krevon.player_state_store import get_channel_number
                _saved_number = get_channel_number()
                if _saved_number is not None:
                    _idx = manager.index_from_channel(_saved_number)
                    if _idx is not None:
                        channel_index = _idx
            except Exception as e:  # noqa: BLE001
                _log.debug("channel-number recall raised: %s", e)
        if channel_index >= len(manager.stations):
            _log.warning("Saved channel index %d out of range; reset to 0",
                         channel_index)
            channel_index = 0

        _log.info("Tuner thread starting at channel_index=%d (%s)",
                  channel_index,
                  manager.stations[channel_index].get("network_name", "?"))

        while not self._stop_event.is_set():
            # Check API queue for control commands.
            ctrl = self._drain_api_queue()
            if ctrl == "exit":
                self._quit_app()
                return
            self._drain_channel_socket()

            # Snapshot the previously-dispatched channel BEFORE applying
            # any new pending command. Used to revert the channel
            # selection if the adult-PIN gate is cancelled (otherwise
            # we'd loop back into the same gated channel and re-prompt
            # forever).
            prev_channel_index = channel_index

            # Apply any pending channel-change command.
            pending = self._take_pending()
            if pending is not None:
                mode, payload = pending
                stations = manager.stations
                if not stations:
                    time.sleep(0.5)
                    continue
                if mode == "stop":
                    self._stopped(stations[channel_index]
                                  if 0 <= channel_index < len(stations) else {})
                    continue
                if mode == "direct":
                    # Hidden-channel hard block. Per-box hidden
                    # channels must be untunable by ANY path — a
                    # direct channel number / digit-buffer commit
                    # included. up/down already skip them and the
                    # guide filters them; this closes the manual-tune
                    # gap (2026-05-15: a hidden channel was
                    # still directly tunable). Mirrors the Mac
                    # player's tuneAndPlay() guard. The hide list is
                    # PIN-protected in the settings UI so a kid can't
                    # un-hide it.
                    try:
                        from krevon import player_settings_store
                        _blocked = set(
                            player_settings_store.get_disabled_channels())
                    except Exception:
                        _blocked = set()
                    if payload in _blocked:
                        _log.info(
                            "channel %s is hidden on this box — "
                            "refusing direct tune", payload)
                        time.sleep(0.2)
                        continue
                    new_idx = manager.index_from_channel(payload)
                    if new_idx is not None:
                        channel_index = new_idx
                elif mode == "rel":
                    # Net up/down delta (accumulated fast presses). Walk
                    # |delta| non-hidden, non-disabled stations in the press
                    # direction so a burst lands directly on the target.
                    # Per-box disable list lives in
                    # runtime/player_settings.json — operator hides
                    # channels they don't want on THIS box (e.g. disc
                    # channel on a player without a drive).
                    try:
                        from krevon import player_settings_store
                        _disabled = set(player_settings_store.get_disabled_channels())
                    except Exception:
                        _disabled = set()
                    n = len(stations)
                    step = 1 if payload > 0 else -1
                    for _ in range(abs(int(payload))):
                        tries = 0
                        while tries < n:
                            channel_index = (channel_index + step) % n
                            tries += 1
                            st = stations[channel_index]
                            if st.get("hidden"):
                                continue
                            if st.get("channel_number") in _disabled:
                                continue
                            break
                elif mode == "play_file":
                    # PPV play-file path: dispatched as a synthetic
                    # tune target. Drop into _play_and_wait, which
                    # handles single-file playback with credit
                    # lifecycle (try_purchase / finalize_watch).
                    # sidecar_subs is optional for backward-compat
                    # in case an older queueing path doesn't include
                    # it; default to empty list.
                    extras = {}
                    if len(payload) == 4:
                        file_path, content_type, sidecar_subs, extras = payload
                    elif len(payload) == 3:
                        file_path, content_type, sidecar_subs = payload
                    else:
                        file_path, content_type = payload
                        sidecar_subs = []
                    # Resolve `station` LOCALLY for play_file. Earlier
                    # versions referenced the loop-scoped `station` set
                    # below, which is `UnboundLocalError` on the first
                    # /play_file after boot before any tune has happened.
                    # Caught by a code-review pass 2026-05-03.
                    try:
                        _pf_station = manager.stations[channel_index]
                    except Exception:
                        _pf_station = {"network_name": "PPV"}
                    self._play_and_wait(file_path, content_type, _pf_station,
                                        sidecar_subs, extras)
                    continue  # back to top of loop, current channel

                # Channel-surf settle. channel_index is now on the target,
                # but if more presses are still landing, DON'T tune yet —
                # loop back, accumulate them, and tune ONCE to the final
                # channel. This collapses a fast up/down burst into a single
                # mpv load instead of thrashing through every intermediate
                # (each a slow network open), which is what left a previous
                # station's content on screen until you slowed down. A
                # single press just sees a ~180ms settle (sub-perceptible).
                if mode in ("direct", "rel") and \
                        self._interruptible_sleep(self._surf_settle_secs):
                    continue
                # Persist for recall_last_channel on next boot.
                try:
                    _st = manager.stations
                    set_channel_index(
                        channel_index,
                        channel_number=_st[channel_index].get("channel_number")
                        if 0 <= channel_index < len(_st) else None)
                except Exception as e:
                    _log.debug("set_channel_index raised: %s", e)

                # Channel-change black-flash. Raise the overlay the
                # instant we're about to hand the screen off to a new
                # layer; the bridge auto-clears on the first frame
                # from mpv / WebEngineView / libretro (or after 8s if
                # the channel is wholly broken). Only fire on a REAL
                # index change — up/down that landed back on the same
                # station, or a direct tune to the current channel,
                # shouldn't flash.
                if (self._transition_bridge is not None
                        and channel_index != prev_channel_index):
                    try:
                        self._transition_bridge.show_black()
                    except Exception as e:
                        _log.debug("show_black raised: %s", e)

            # Re-clamp against the LIVE station list: reload_data (fired
            # by the sync agent after every DB swap) can shrink
            # manager.stations mid-loop, and channel_index was only
            # bounds-checked once at startup — indexing past the end
            # killed the tuner thread (frozen TV) before _run_forever
            # existed; now it would cost a full loop restart. Clamp
            # cheaply instead and keep the session.
            stations_now = manager.stations
            if not stations_now:
                if self._interruptible_sleep(1.0):
                    continue
                continue
            if channel_index >= len(stations_now):
                _log.warning(
                    "station list shrank to %d entries; clamping channel "
                    "index %d -> 0", len(stations_now), channel_index)
                channel_index = 0
            station = stations_now[channel_index]
            net_type = station.get("network_type")
            net_name = station.get("network_name", "?")
            ch_num = station.get("channel_number")

            # Adult PIN gate intercept (v2). If this channel is in the
            # gated set AND no active 15-min unlock window, open the
            # PIN prompt + hold the tune. The previous channel keeps
            # streaming under the QML overlay until PIN entry completes.
            from krevon.qt.adult_gate import AdultPinGate as _APG
            _gate = _APG.shared()
            # SECURITY: never evaluate the gate against an unknown
            # list. No-op once the persisted cache is preloaded or a
            # refresh succeeded; only a never-synced box waits here
            # once. Closes the "switched to adult a few times with no
            # PIN until the gate engaged" window (2026-05-18).
            if ch_num is not None:
                try:
                    _mu = (manager.server_conf.get("master_url") or "").strip()
                    _gate.ensure_gated_list_loaded(_mu)
                except Exception as _e:
                    _log.warning("adult gate ensure-loaded failed: %s", _e)
            if ch_num is not None and _gate.gate(int(ch_num)):
                _log.info("adult-gated channel %s — holding tune for PIN",
                          ch_num)
                # Park here until PIN unlocks the window OR the user
                # cancels OR a fresh channel-change command arrives.
                while not self._stop_event.is_set():
                    snap = _gate.snapshot()
                    if not snap["prompt_active"]:
                        break  # cancelled
                    if snap["unlocked"]:
                        break  # PIN succeeded
                    if self._interruptible_sleep(0.25):
                        # Fresh channel change — drop the gate state
                        # and let the new pending command win.
                        _gate.cancel_prompt()
                        break
                # If still locked (cancelled / interrupted), revert
                # channel_index to whatever was playing before this
                # tune attempt and loop. Without the revert we'd
                # immediately re-fire the gate on the next iteration.
                if not _gate.is_unlocked():
                    channel_index = prev_channel_index
                    continue
                # PIN succeeded. Clear the prompt state so the QML
                # overlay hides + the bridge's poll picks it up.
                _gate.consume_pending()

            # On-screen channel info banner — fires on every tune
            # regardless of station type. Standard stations enrich
            # the text from live now-showing metadata; everything
            # else (music / loop / web / streaming / guide /
            # emulator / ppv) shows the per-station fallback fields
            # (channel_logo + info_banner_title + info_banner_
            # subtitle) configured in the Station editor.
            #
            # Throttled by tracking the previous channel — fire only
            # on actual channel changes, not on every loop iter.
            if not hasattr(self, "_last_banner_channel") or \
                    self._last_banner_channel != channel_index:
                if ch_num is not None and net_name and net_name != "?":
                    self._show_channel_banner(station)
                # Channel changed — seed sticky-subs from the per-box
                # "subtitles default" preference (Playback section,
                # L3b). Default-off boxes clear (historical behavior);
                # default-on boxes start every fresh tune with subs.
                # Within a channel, the file-loaded callback in
                # mpv_item keeps subs ON across clip transitions.
                try:
                    from krevon.qt import mpv_item as _mpv_item
                    from krevon import player_settings_store as _pss
                    if _pss.get_subtitles_default_on():
                        _mpv_item.set_sticky_subs(True)
                    else:
                        _mpv_item.clear_sticky_subs()
                except Exception:
                    pass
                self._last_banner_channel = channel_index

            # The household's media key goes only to the server: a
            # streaming channel's outside stream hosts got it too, as an
            # HTTP header on every request mpv made (release review
            # 2026-12-04). Off for those, on for everything else.
            _media_auth = getattr(self._mpv, "media_auth", None)
            if _media_auth is not None:
                _media_auth(net_type != "streaming")

            # Phase 3 dispatches by channel type. Web / emulator /
            # PPV / guide channels arrive in later phases.
            if net_type == "standard" or net_type == "playlist":
                # Playlist routes through the standard tuner: both consume
                # liquid_blocks via get_play_point. The block-plan shape
                # is identical (single-entry plan pointing at one video);
                # only how master generates the blocks differs.
                self._tune_standard_station(station, channel_index)
            elif net_type == "music":
                # Music: HTTP-mode-aware library-by-tag enumeration
                # with cover-art overlay per track.
                self._tune_music_station(station)
            elif net_type == "loop":
                # Loop stations: enumerate every video file under
                # content_dir and play them in a single mpv playlist.
                # Source-of-truth is the directory itself (not a
                # library category), so we enumerate by path rather
                # than by tag — bypasses the adult-category default-
                # exclude that other library reads apply. Order is
                # SHUFFLED by default (matches the Mac player); set
                # station.loop_shuffle=false for fixed alphabetical order.
                self._tune_loop_station(station)
            elif net_type == "web":
                self._tune_web_station(station)
            elif net_type == "emulator":
                self._tune_emulator_station(station)
            elif net_type == "guide":
                self._tune_guide_station(station)
            elif net_type == "streaming":
                self._tune_streaming_station(station)
            elif net_type == "ppv":
                # PPV browse channels are network_type="web" (handled
                # above) and PPV play_and_wait arrives via the play_file
                # API command (handled in main loop). A literal
                # network_type="ppv" station shouldn't exist in the
                # current API surface, so this is defensive only.
                _log.warning(
                    "channel_type=ppv on station %s (ch %s) — PPV is "
                    "served as a web channel. Idling.",
                    net_name, ch_num,
                )
                self._mpv.send_command("stop")
                _now_status_socket_write(
                    "playing", net_name, ch_num,
                    title="PPV (use the PPV web channel)",
                )
                self._wait_for_change(timeout=300.0)
            else:
                _log.warning("Unknown network_type=%r on %s; idling",
                             net_type, net_name)
                # Bounded so a station-conf fix landing via sync
                # self-heals without a manual channel flip.
                self._wait_for_change(timeout=300.0)

    def _stopped(self, station: dict) -> None:
        """The remote's Stop on a channel (2026-12-03): playback stops and
        the channel's off-air pattern loops until the next channel change,
        as the Mac player's Stop leaves it. It used to send "exit", which
        ended the tuner and left the TV frozen with a dead remote."""
        net_name = station.get("network_name", "")
        _log.info("Stop: playback stopped on %s until the next channel change",
                  net_name or "?")
        pattern = (_screens.resolve(station, "offair")
                   or "runtime/off_air_pattern.mp4")
        self._take_pending_screens(pattern)
        try:
            self._mpv.send_command("set", "loop-file", "inf")
            self._mpv.play(pattern)
        except Exception as e:
            _log.warning("stop: off-air pattern play raised: %s", e)
        _now_status_socket_write("stopped", net_name,
                                 station.get("channel_number"), title="Stopped")
        self._wait_for_change()
        try:
            self._mpv.send_command("set", "loop-file", "no")
        except Exception:
            pass

    # ---------------- channel-change banner ----------------

    def _show_channel_banner(self, station: dict) -> None:
        """Fire the on-screen "now showing" info banner. Applies to
        every station type — admin-supplied fallback fields
        (channel_logo + info_banner_title + info_banner_subtitle)
        carry the load for types without per-block episode info, and
        standard stations enrich on top of those with live show
        data via /system/now-showing.

        The actual fetch + state mutation happens in the player API's
        /player/info_banner endpoint (same path the Sofabaton U2 Info
        button hits) so the QML overlay only has to listen on one
        channel. Body carries the per-station fields so the endpoint
        doesn't have to read them from station_io while the tuner
        thread holds it.
        """
        def _fire():
            try:
                import requests
                try:
                    from krevon.station_manager import StationManager as _SM
                    conf = _SM().server_conf or {}
                except Exception:
                    conf = {}
                port = listen_port.port(conf)
                requests.post(
                    f"http://127.0.0.1:{port}/player/info_banner",
                    json={
                        "channel_number": int(station.get("channel_number") or 0),
                        "network_name": station.get("network_name") or "",
                        "network_type": station.get("network_type") or "",
                        "channel_logo": station.get("channel_logo") or "",
                        "info_banner_title": station.get("info_banner_title") or "",
                        "info_banner_subtitle": station.get("info_banner_subtitle") or "",
                    },
                    timeout=2.0,
                )
            except Exception as e:
                # No fallback — the legacy mpv.show_text corner banner
                # was retired 2026-05-01. If this POST fails the user
                # just doesn't see a banner this tune, which is benign.
                _log.debug("info_banner trigger failed: %s", e)

        # Fire-and-forget: this POST sat ON the tune path and could
        # stall a channel change up to its 2s timeout (2026-06-10
        # review — keep network off the tune-critical path).
        threading.Thread(target=_fire, name="Krevon-InfoBanner",
                         daemon=True).start()

    # ---------------- squeezed end credits ----------------
    # The credits play in a box at the upper right (left, right, top,
    # bottom margins as screen fractions); the Coming Up Next promo
    # fills the big space (2026-10-06: the show's credits in the smaller
    # box, the Coming Up bumper in the bigger space).
    # left, right, top, bottom margins: the box fills the right column
    # from the promo's divider (0.53) to the screen edge (touching both
    # the divider and the screen edge), its top level
    # with the promo's header. Player.qml squeezePanel mirrors it.
    _SQUEEZE_BOX = (0.53, 0.0, 0.08, 0.45)
    _SQUEEZE_STEPS = 10

    def _squeeze_margins(self, t: float) -> None:
        """t = 0 full frame … 1 squeezed into the box."""
        m = self._mpv.mpv
        left, right, top, bottom = self._SQUEEZE_BOX
        m["video-align-x"] = 0.0
        m["video-align-y"] = 0.0
        m["video-margin-ratio-left"] = left * t
        m["video-margin-ratio-right"] = right * t
        m["video-margin-ratio-top"] = top * t
        m["video-margin-ratio-bottom"] = bottom * t

    def _squeeze_on(self, station: dict, next_path, seconds: float) -> None:
        """Shrink the picture into the credits box (≈0.4 s ease) and
        raise the Coming Up Next panel around it for the rest of the
        entry."""
        try:
            for k in range(1, self._SQUEEZE_STEPS + 1):
                self._squeeze_margins(k / self._SQUEEZE_STEPS)
                if self._interruptible_sleep(0.04):
                    break
        except Exception as e:  # noqa: BLE001
            _log.info("squeeze: mpv margins unavailable (%s)", e)
            return
        self._squeeze_active = True

        def _fire():
            info = _squeeze_next_info(station, next_path)
            try:
                import requests
                port = listen_port.port(StationManager().server_conf)
                requests.post(f"http://127.0.0.1:{port}/player/overlay/squeeze",
                              json={"on": True, "seconds": max(1.0, seconds),
                                    "channel_number": int(station.get("channel_number") or 0),
                                    "channel_logo": station.get("channel_logo") or "",
                                    "network_name": station.get("network_name") or "",
                                    **info}, timeout=2.0)
            except Exception as e:  # noqa: BLE001
                _log.debug("squeeze overlay on failed: %s", e)
        threading.Thread(target=_fire, name="Krevon-Squeeze", daemon=True).start()

    def _squeeze_off(self) -> None:
        """Full-frame picture again; panel down. Safe to call any time."""
        try:
            self._squeeze_margins(0.0)
        except Exception:  # noqa: BLE001
            pass
        self._squeeze_active = False

        def _fire():
            try:
                import requests
                port = (StationManager().server_conf or {}).get("server_port") or 7979
                requests.post(f"http://127.0.0.1:{port}/player/overlay/squeeze",
                              json={"on": False}, timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=_fire, name="Krevon-Squeeze", daemon=True).start()

    def _log_idle(self, net_name: str, why: str) -> None:
        """Log an idle-channel condition: WARNING the first time per
        outage, debug on the 45s retry probes (see _idle_warned)."""
        if net_name in self._idle_warned:
            _log.debug("still idle on %s: %s", net_name, why)
        else:
            self._idle_warned.add(net_name)
            _log.warning("%s — idling on %s (will re-probe every 45s)",
                         why, net_name)

    # ---------------- standard scheduled-content playback ----------------

    def _tune_standard_station(self, station: dict, channel_index: int) -> None:
        """Play scheduled content for a standard station until the
        user changes channel.

        Mirrors the legacy ``StationPlayer.play_slot`` →
        ``_play_from_point`` flow: get a PlayPoint covering "now",
        iterate ``play_point.plan[play_point.index:]`` calling
        ``mpv_item.play()`` for each entry's file path with the
        correct skip, block for the entry's duration or until
        channel change.
        """
        net_name = station.get("network_name", "?")
        ch_num = station.get("channel_number")
        liquid = LiquidManager()

        try:
            play_point = liquid.get_play_point(net_name, datetime.datetime.now())
        except (ScheduleNotFound, ScheduleQueryNotInBounds) as e:
            self._log_idle(net_name, f"schedule lookup: {e}")
            # BOUNDED idle: re-probe so the channel recovers on its own
            # once sync lands a fresh schedule (reload_data arrives
            # mid-wait but nothing else re-evaluates this channel —
            # without the timeout the box stayed black until a manual
            # channel flip). 10 s, not 45: a lookup is a dict read, and
            # 45 s of black was the visible cost (review 2026-10-01).
            self._wait_for_change(timeout=10.0)
            return
        except Exception as e:
            self._log_idle(net_name, f"schedule lookup unexpected error: {e}")
            self._wait_for_change(timeout=45.0)
            return

        if play_point is None or not getattr(play_point, "plan", None):
            # No playable plan from the schedule — could be:
            #   * Explicit off-air block (event=offair / event=signoff
            #     in the day_block, or auto-emitted offair from a
            #     scheduling gap). Plan is intentionally empty; the
            #     player is expected to render sign-off cinematic +
            #     off-air pattern itself.
            #   * Genuine scheduling failure (no block covering now).
            # Try the off-air auto-render path first; fall through to
            # _wait_for_change only if we can't even identify the
            # block as off-air. (2026-05-13 feature request:
            # default off-air = cinematic + pattern, no schema work.)
            if self._tune_offair_fallback(station, net_name):
                return
            self._log_idle(net_name, "no scheduled plan right now")
            self._wait_for_change(timeout=45.0)
            return

        # A plan resolved — reset the idle-warn throttle so the NEXT
        # outage on this channel warns loudly again.
        self._idle_warned.discard(net_name)

        # initial_skip applies only to the first entry — it's the
        # offset INTO that entry from when the schedule started. After
        # the first entry, subsequent entries play from start.
        initial_skip = float(getattr(play_point, "offset", 0) or 0)
        plan_slice = play_point.plan[play_point.index:]

        def _next_show_path(i):
            """The next programme after entry i in this block: the first
            later feature from a different file (a carryover's next show
            is its own block's feature). None → the next block."""
            here = getattr(plan_slice[i], "path", None)
            for e in plan_slice[i + 1:]:
                if getattr(e, "content_type", "feature") in ("feature", None) \
                        and getattr(e, "path", None) != here:
                    return e.path
            return None

        for i, entry in enumerate(plan_slice):
            if self._stop_event.is_set() or self._has_pending():
                return
            entry_skip = float(getattr(entry, "skip", 0) or 0)
            # total_skip = where to SEEK INTO THE FILE (entry.skip is
            # the file's per-entry trim; initial_skip is how far past
            # this entry's air-start we joined late)
            total_skip = entry_skip + initial_skip
            # wait_secs = how long this entry's slot is on AIR from
            # the moment we started playing. NOT duration - total_skip
            # (that conflates file-position with airtime-position).
            wait_secs = max(0.5, float(entry.duration or 0) - initial_skip)
            # The remote and Home page show the PROGRAMME this entry airs
            # in (its show/episode or movie), never a commercial's file.
            try:
                from krevon import now_programme
                programme = now_programme.for_plan(
                    play_point.plan, play_point.index + i)
            except Exception:  # noqa: BLE001
                programme = None
            self._play_entry(entry, station, total_skip=total_skip,
                             wait_secs=wait_secs,
                             next_path=_next_show_path(i),
                             programme=programme,
                             block_title=getattr(play_point, "block_title", None))
            initial_skip = 0  # only the FIRST entry consumes the offset

    def _play_entry(self, entry, station: dict, total_skip: float = 0,
                    wait_secs: float = 0, next_path=None,
                    programme: Optional[dict] = None,
                    block_title: Optional[str] = None) -> None:
        """Play a single scheduled entry. Block for ``wait_secs`` (the
        entry's airtime remaining from now) or until a channel-change
        command arrives. ``total_skip`` is where to seek INTO the
        file before playback (entry.skip + initial_skip)."""
        path = getattr(entry, "path", None)
        content_type = getattr(entry, "content_type", "feature")
        title = (
            getattr(entry, "title", None)
            or (os.path.basename(path) if path else "Unknown")
        )

        if not path:
            _log.warning("scheduled entry has no path; skipping")
            return
        # A squeeze that outlived its entry (an exception, a crash in
        # the panel thread) must never carry into the next programme.
        if getattr(self, "_squeeze_active", False):
            self._squeeze_off()

        # The shipped black "be right back" filler that pads a short
        # slot becomes this channel's Station ID, looped for exactly the
        # gap and cut cleanly at its end (release review 2026-11-28).
        # Schedules are untouched: the swap happens here, at play time.
        station_id = (_screens.station_id_for(station)
                      if _screens.is_gap_filler(path) else "")
        if station_id:
            self._play_station_id(station, station_id, path, total_skip, wait_secs,
                                  next_path=next_path)
            return

        # Resolve via media_path so HTTP-mode auth path applies.
        try:
            from krevon.media_path import resolve_library_path
            url = resolve_library_path(path)
        except Exception:
            url = path

        # Per-show preferred audio language (multi-audio files). Look up
        # from the local (synced) library so mpv selects e.g. the
        # English track even when the file flags Japanese as default.
        audio_lang = None
        try:
            from krevon.library_io import LibraryIO
            _io = LibraryIO()
            audio_lang = _io.get_preferred_audio_lang(path)
            # Per-show subtitle default: auto-enable that language unless
            # the viewer has manually changed subs on this channel.
            sub_lang = _io.get_preferred_subtitle_lang(path)
            if sub_lang:
                from krevon.qt import mpv_item as _mpv_item
                if not _mpv_item.sub_user_touched():
                    _mpv_item.set_sticky_subs(True)
                    _mpv_item.set_sticky_sub_lang(sub_lang)
        except Exception as e:  # noqa: BLE001
            _log.debug("preferred-audio/sub lookup failed for %s: %s", path, e)

        # Tell MpvItem to play. python-mpv is thread-safe so calling
        # play() from the tuner thread is fine — render still happens
        # on the Qt render thread when the FBO is bound.
        _log.info("play[%s ch%s]: %s (file_skip=%.1f wait=%.1fs)",
                  station.get("network_name"), station.get("channel_number"),
                  url, total_skip, wait_secs)
        try:
            t0 = time.monotonic()
            # Pass start= as a loadfile option so mpv begins at the
            # right offset from the FIRST byte. The previous "play()
            # then post-load seek after 200ms" pattern raced HTTP+AVI:
            # if mpv hadn't read the AVI index yet, the seek silently
            # landed at frame 0. Seen on a Linux player right
            # after cutover — every tune-back to Crime TV restarted
            # the same episode at the same spot despite the cursor
            # advancing correctly. start= avoids the race entirely.
            self._mpv.play(url, start_seconds=total_skip, audio_lang=audio_lang)
            play_ms = (time.monotonic() - t0) * 1000
            if play_ms > 50:
                _log.info("mpv.play took %.0fms for %s", play_ms, url)
        except Exception as e:
            _log.warning("mpv.play raised for %s: %s", url, e)
            return

        from krevon import now_programme as _np
        shown = _np.status_fields(programme)
        if not shown:
            # No library row for the block's feature: its block title,
            # else the network; a feature's own name; never a
            # commercial's or bump's file name.
            if content_type in ("feature", None, ""):
                shown = {"title": getattr(entry, "title", None)
                         or _readable_name(path)}
            elif block_title and block_title != "Unknown":
                shown = {"title": block_title}
            else:
                shown = {"title": station.get("network_name", "")}
        _now_status_socket_write(
            "playing",
            station.get("network_name", "?"),
            station.get("channel_number"),
            file_path=path,
            content_type=content_type,
            **shown,
        )

        # Wait until the entry's airtime expires OR a channel-change
        # arrives — and watch mpv for early end (dead stream, deleted
        # file, container shorter than its library duration). Sleeping
        # out the whole slot on a failed entry meant a black screen for
        # up to the entry's full remaining airtime; now we advance to
        # the next plan entry within ~1s. The 3s grace skips the window
        # where mpv is still opening the file (idle_active is briefly
        # true between loadfiles).
        deadline = time.monotonic() + max(0.5, wait_secs or 60.0)
        grace_until = time.monotonic() + 3.0
        # Squeezed end credits (per-station squeeze_credits, 2026-10-06):
        # credits_at is the FILE second the credits roll (master plan,
        # after the last spoken line); this entry started at total_skip.
        squeeze_at = None
        # A COMMERCIAL can carry it too (credits_at = its own start):
        # the first ad after an episode whose credits have talking in
        # them, or none (credits_cut.squeeze_on_commercials).
        credits_at = getattr(entry, "credits_at", None)
        if station.get("squeeze_credits") and credits_at is not None:
            rel = float(credits_at) - float(total_skip)
            if rel < (wait_secs or 0) - 3.0:
                squeeze_at = time.monotonic() + max(0.0, rel)
        squeezed = False
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                if (squeeze_at is not None and not squeezed
                        and time.monotonic() >= squeeze_at):
                    squeezed = True
                    self._squeeze_on(station, next_path, remaining)
                    continue
                step = min(1.0, remaining)
                if squeeze_at is not None and not squeezed:
                    step = max(0.05, min(step, squeeze_at - time.monotonic()))
                if self._interruptible_sleep(step):
                    return   # channel change / stop
                if time.monotonic() >= grace_until and self._mpv.playback_ended():
                    left = deadline - time.monotonic()
                    if left > 5.0:
                        _log.info("entry ended %.0fs early (%s) — advancing "
                                  "to next plan entry", left, title)
                    return
        finally:
            if squeezed:
                self._squeeze_off()

    def _play_station_id(self, station: dict, clip: str, filler_path: str,
                         offset: float, wait_secs: float, next_path=None) -> None:
        """Show the channel's Station ID for the filler's airtime. The
        clip is a seamless loop (screens.ID_SECONDS): mpv loops it and
        the deadline cuts it, so a 3 s gap and a 77 s gap both end on
        time. A tune-in part-way through the gap joins the loop where
        it would be."""
        start = (offset % _screens.ID_SECONDS) if offset and offset > 0 else 0.0
        _log.info("play[%s ch%s]: station ID %s for %.1fs (in place of %s)",
                  station.get("network_name"), station.get("channel_number"),
                  clip, wait_secs, filler_path)
        try:
            self._mpv.send_command("set", "loop-file", "inf")
            self._mpv.play(clip, start_seconds=start)
        except Exception as e:  # noqa: BLE001
            _log.warning("mpv.play raised for %s: %s", clip, e)
            return
        _now_status_socket_write(
            "playing", station.get("network_name", "?"), station.get("channel_number"),
            title="Station ID", file_path=filler_path, content_type="bump")
        corner = wait_secs >= self._COMING_UP_MIN_S
        if corner:
            self._coming_up_on(station, next_path, wait_secs)
        try:
            self._interruptible_sleep(max(0.5, wait_secs or 0.5))
        finally:
            try:
                self._mpv.send_command("set", "loop-file", "no")
            except Exception:  # noqa: BLE001
                pass
            if corner:
                self._coming_up_off()

    # A Station ID shorter than this gets no "Coming up next" corner: it
    # would flash on and off.
    _COMING_UP_MIN_S = 5.0
    # Bumped by every on and off: a lookup that finishes after its Station
    # ID already ended (a quick channel change) must not raise the corner.
    # Also sent with each request: the on and off posts go out on separate
    # threads, and the server drops one older than the last it saw (an
    # "on" landing after its "off" would leave the corner over the next
    # channel). Taken from the monotonic clock, so a restarted tuner (or
    # player) still counts up past what the server last saw.
    _coming_up_gen = 0

    def _next_coming_up_gen(self) -> int:
        self._coming_up_gen = max(self._coming_up_gen + 1, time.monotonic_ns())
        return self._coming_up_gen

    def _coming_up_on(self, station: dict, next_path, seconds: float) -> None:
        """Raise the "Coming up next" corner over the Station ID: the
        programme after the gap (the next show in this block, else the
        station's next block) and the time it starts — when the gap ends.
        No corner when the gap runs into an off-air block: the channel
        signs off next, nothing is coming up."""
        ends = datetime.datetime.now() + datetime.timedelta(seconds=seconds)
        gen = self._next_coming_up_gen()

        def _fire():
            info = _squeeze_next_info(station, next_path)
            title = info.get("show_title") or ""
            if not title or gen != self._coming_up_gen:
                return
            if not next_path and info.get("off_air_next"):
                return
            seconds_left = (ends - datetime.datetime.now()).total_seconds()
            if seconds_left < 1.0:
                return
            starts = info.get("starts_at") or _coming_up_time(ends)
            if gen != self._coming_up_gen:
                return
            try:
                import requests
                port = listen_port.port(StationManager().server_conf)
                requests.post(f"http://127.0.0.1:{port}/player/overlay/coming_up",
                              json={"on": True, "seconds": seconds_left,
                                    "show_title": title, "starts_at": starts,
                                    "gen": gen},
                              timeout=2.0)
            except Exception as e:  # noqa: BLE001
                _log.debug("coming-up corner on failed: %s", e)
        threading.Thread(target=_fire, name="Krevon-ComingUp", daemon=True).start()

    def _coming_up_off(self) -> None:
        gen = self._next_coming_up_gen()

        def _fire():
            try:
                import requests
                port = listen_port.port(StationManager().server_conf)
                requests.post(f"http://127.0.0.1:{port}/player/overlay/coming_up",
                              json={"on": False, "gen": gen}, timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=_fire, name="Krevon-ComingUp", daemon=True).start()

    # ---------------- off-air fallback ----------------

    # (station, monotonic time) of an off-air block that ran out while
    # this TV stayed on it: an off-air block on the same station starting
    # right after it goes straight to the pattern instead of playing the
    # sign-off again (2026-12-03: it replayed every 30 min all night). A
    # tune-in, or off-air after programming, still gets the sign-off.
    _offair_continues: Optional[tuple] = None
    _OFFAIR_ROLLOVER_S = 15.0

    def _take_pending_screens(self, *paths) -> None:
        waiting = [p for p in paths if _screens.has_pending(p)]
        if not waiting:
            return
        try:
            self._mpv.stop()
        except Exception:  # noqa: BLE001
            pass
        for p in waiting:
            if _screens.take_pending(p, tries=5):
                _log.info("screens: newer %s put in place", os.path.basename(p))

    def _playlist_pos(self) -> int:
        """mpv's playlist position, -1 when it can't say."""
        try:
            return int(self._mpv.playlist_pos())
        except Exception:  # noqa: BLE001
            return -1

    def _tune_offair_fallback(self, station: dict, net_name: str) -> bool:
        """Render an off-air block as: sign-off cinematic played once,
        followed by the off-air pattern looped until tune-away or the
        block ends.

        Returns True if the off-air path took over (caller should
        return immediately); False if this tune-in doesn't look like
        an off-air situation we can handle (caller falls through to
        the standard "no plan, idle" handler).

        Resolution order for the media paths (krevon/screens.py):
          1. the channel's own Goodnight / Off-air the master rendered
             (runtime/screens/<slug>.goodnight.mp4 / .offair.mp4) —
             they say when the channel is back and what is on first
          2. `station.sign_off_video` / `station.off_air_video`
          3. `runtime/signoff.mp4` / `runtime/off_air_pattern.mp4`
             (the generic versions, shipped with every install)

        Before 2026-05-13 the player just `_wait_for_change`'d when
        the plan was empty, leaving a black screen on every off-air
        block. The goal is the broadcast-tradition "sign off then
        loop the test pattern" experience without having to author
        explicit `event=signoff` cells on every off-air slot.
        """
        # Confirm this is actually an off-air block — i.e. master has
        # a block covering "now" but with no playable plan. If there's
        # no covering block at all, it's a schedule gap (genuine
        # failure) and the caller should keep the original idle
        # behavior.
        try:
            from krevon.liquid_manager import LiquidManager
            block = LiquidManager().get_programming_block(
                net_name, datetime.datetime.now(),
            )
        except Exception:
            block = None
        if block is None:
            return False

        block_remaining = None
        try:
            end_time = getattr(block, "end_time", None)
            if end_time:
                block_remaining = max(
                    0.0,
                    (end_time - datetime.datetime.now()).total_seconds(),
                )
        except Exception:
            block_remaining = None

        sign_off_path = _screens.resolve(station, "goodnight")
        off_air_path = _screens.resolve(station, "offair")

        if not (sign_off_path or off_air_path):
            # Nothing to play — let the caller idle as before so we
            # don't pretend we handled it.
            _log.info(
                "off-air fallback for %s: no sign_off or off_air media "
                "configured, idling",
                net_name,
            )
            return False

        # Still on the same off-air channel since its last block: the
        # sign-off was seen already; only a tune-in shows it again.
        prev = self._offair_continues
        continuing = bool(prev) and prev[0] == net_name and \
            time.monotonic() - prev[1] < self._OFFAIR_ROLLOVER_S
        self._offair_continues = None
        if continuing and off_air_path:
            sign_off_path = ""

        _log.info(
            "off-air fallback for %s: sign_off=%s off_air=%s remaining=%.0fs",
            net_name,
            sign_off_path or ("(seen; still off the air)" if continuing else "(none)"),
            off_air_path or "(none)",
            block_remaining if block_remaining is not None else -1,
        )

        # A newer Goodnight / Off-air the sync could not put in place while
        # this TV played the old one (Windows keeps an open file): let go
        # of it and swap the new one in, so a TV left on an off-air channel
        # gets tonight's text within the half hour (2026-12-04).
        self._take_pending_screens(sign_off_path, off_air_path)

        # What the TV is showing, for the portal and the remote: without
        # this the status kept naming whatever played before (2026-12-03:
        # "Station ID" for a whole night off the air).
        _now_status_socket_write("off_air", net_name,
                                 station.get("channel_number"),
                                 title="Off the air")

        # Stop any prior loop flag so the cinematic doesn't loop.
        try:
            self._mpv.send_command("set", "loop-file", "no")
        except Exception:
            pass

        cinematic_played_seconds = 0.0
        # The pattern waits in mpv's playlist behind the sign-off, looping
        # as its own file option, so mpv goes straight from one to the
        # other: the Goodnight's last frame is the Off-air loop's first
        # (2026-12-04), and a load after the sign-off ended showed black
        # in between. The Mac player queues them the same way.
        queued = False
        if sign_off_path:
            try:
                self._mpv.play(sign_off_path)
            except Exception as e:
                _log.warning("off-air sign-off play raised: %s", e)
                sign_off_path = ""  # fall through to pattern-only
        if sign_off_path and off_air_path:
            try:
                self._mpv.send_command("loadfile", off_air_path, "append", "loop-file=inf")
                queued = True
            except Exception as e:  # noqa: BLE001
                _log.debug("off-air pattern queue raised: %s", e)

        if sign_off_path:
            # Wait for the cinematic to finish by polling mpv's
            # `eof-reached` property every 0.5s. Original draft probed
            # `duration` once with a 0.5s warm-up — but that window
            # is too short for mpv to read enough of the file header
            # to populate duration, so the probe returned 0 and the
            # 6-min ceiling kicked in. Effect: sign-off plays, freezes
            # on last frame, pattern doesn't show up for 5+ minutes.
            # The poll loop bails as soon as mpv actually finishes
            # decoding the file (eof-reached flips to True), with a
            # ceiling of 6 min as the safety bound for the unlikely
            # case mpv's property never updates.
            ceiling = 360.0
            if block_remaining is not None:
                ceiling = min(ceiling, block_remaining)
            elapsed = 0.0
            started = False
            while elapsed < ceiling:
                if self._stop_event.is_set() or self._has_pending():
                    return True
                # The end of the clip, the way the rest of the tuner sees
                # it: mpv idle, or at EOF (2026-12-03). mpv runs without
                # keep-open, so at the end it goes idle and eof-reached
                # never turns true; this loop then sat on the clip's last
                # frame, the faded-out end of the goodnight screen, for
                # the full 6-minute ceiling. Idle only counts once the
                # clip has started, so the moment before it loads isn't
                # taken for its end; a clip that never starts is given
                # up on after 5 s.
                if queued and self._playlist_pos() >= 1:
                    break           # mpv moved on to the queued pattern
                ended = self._mpv.playback_ended()
                if not ended:
                    started = True
                elif started or elapsed >= 5.0:
                    queued = False  # nothing moved on: load the pattern
                    break
                self._interruptible_sleep(0.5)
                elapsed += 0.5
            cinematic_played_seconds = elapsed

        if self._stop_event.is_set() or self._has_pending():
            return True

        # Pattern phase — loop the off-air pattern for the rest of the
        # block, or indefinitely if we don't know the block end. Loop
        # via mpv's loop-file=inf so the file re-plays on EOF without
        # the tuner thread re-issuing loadfile every cycle.
        if off_air_path:
            if not (queued and self._playlist_pos() >= 1):
                try:
                    self._mpv.send_command("set", "loop-file", "inf")
                    self._mpv.play(off_air_path)
                except Exception as e:
                    _log.warning("off-air pattern play raised: %s", e)
            # Sleep for the remaining block duration, or fall back to
            # a long interruptible idle if we don't know.
            if block_remaining is not None:
                remaining_after_cinematic = max(
                    0.5, block_remaining - cinematic_played_seconds,
                )
                self._interruptible_sleep(remaining_after_cinematic)
            else:
                # Unknown block end — re-check the schedule every 60s so
                # off-air yields to programming when the block rolls over.
                self._wait_for_change(timeout=60.0)
            # When the loop exits (block ended or tune-away), clear
            # the loop-file flag so the next tune doesn't inherit it.
            try:
                self._mpv.send_command("set", "loop-file", "no")
            except Exception:
                pass
            # The block ran out with this TV still here: if the next
            # block is off the air too, no second sign-off.
            if not (self._stop_event.is_set() or self._has_pending()):
                self._offair_continues = (net_name, time.monotonic())

        return True

    # ---------------- loop stations ----------------

    def _tune_loop_station(self, station: dict) -> None:
        """Loop a directory of video files. Source-of-truth is
        ``station['content_dir']``; files under it are enumerated and
        played as a single mpv playlist with ``loop-playlist=inf``.

        Order is SHUFFLED every time the channel is tuned (the default,
        matching the Mac player). Set ``station['loop_shuffle']=false``
        for fixed alphabetical order (the listing endpoint sorts on the
        way out).

        HTTP mode: fetches the listing from master's
        ``/library/entries/by-content-dir`` (path-scoped, no category
        filter — bypasses the adult default-exclude since the station
        config already authorizes the path) and rewrites each entry
        to a ``/media/stream/<canonical>`` URL via
        ``media_path.resolve_library_path``.

        NFS mode: ``os.walk`` the local mount, filter by video
        extension."""
        net_name = station.get("network_name", "?")
        ch_num = station.get("channel_number")
        content_dir = (station.get("content_dir") or "").strip()
        if not content_dir:
            _log.warning("loop station %s has no content_dir — idling", net_name)
            self._wait_for_change(timeout=300.0)
            return

        try:
            from krevon.station_manager import StationManager as _SM
            conf = _SM().server_conf or {}
        except Exception:
            conf = {}

        from krevon.media_path import resolve_library_path as _rlp
        video_exts = {".mp4", ".mkv", ".webm", ".m4v", ".mov", ".avi",
                      ".mpg", ".mpeg", ".ts", ".3gp"}

        master_url = (conf.get("master_url") or "").rstrip("/")
        if not master_url:
            _log.warning("loop %s: no master_url configured; idling",
                         net_name)
            self._wait_for_change()
            return

        urls: list = []
        try:
            import requests as _requests
            # Send the media-auth secret so master authorizes the
            # listing for adult-content_dir loop stations (the §13.7
            # strip otherwise empties an adult playlist — the player
            # has no portal session / X-Adult-Token). Same secret
            # the player already streams the files with; resolved via
            # the cross-process-safe path (server_conf is empty in
            # the GUI process — the separate-process trap).
            _sec = (conf.get("cached_media_secret") or "").strip()
            if not _sec:
                try:
                    from krevon.media_secret_refresh import _load_cached
                    _sec = (_load_cached()[1] or "").strip()
                except Exception:  # noqa: BLE001
                    _sec = ""
            _hdrs = {"X-Krevon-Media-Auth": _sec} if _sec else {}
            r = _requests.get(
                f"{master_url}/library/entries/by-content-dir",
                params={"path": content_dir},
                headers=_hdrs,
                timeout=10,
            )
            if not r.ok:
                _log.warning("loop %s: listing HTTP %s", net_name, r.status_code)
                self._wait_for_change()
                return
            data = r.json() or {}
            for e in (data.get("entries") or []):
                realpath = e.get("realpath") or ""
                ext = os.path.splitext(realpath)[1].lower()
                if ext and ext not in video_exts:
                    continue
                canonical = e.get("path") or ""
                if not canonical:
                    continue
                url = _rlp(canonical)
                if url:
                    urls.append(url)
        except Exception as e:
            _log.warning("loop %s: listing fetch failed: %s", net_name, e)
            self._wait_for_change()
            return

        if not urls:
            _log.warning("loop station %s: no playable files in %s — idling",
                         net_name, content_dir)
            self._wait_for_change()
            return

        # Shuffle by DEFAULT — matches the Mac player, which always
        # shuffles loop stations. A loop/adult channel should start on a
        # different file each tune, not always the alphabetically-first
        # one. Only an explicit ``loop_shuffle: false`` keeps in-order
        # (unset / null → shuffle).
        _shuffle = station.get("loop_shuffle")
        if _shuffle is None:
            _shuffle = True
        if _shuffle:
            import random
            random.shuffle(urls)
            order_label = "shuffled"
        else:
            order_label = "in-order"
        _log.info("loop station %s (ch %s): %d file(s) loaded (%s)",
                  net_name, ch_num, len(urls), order_label)

        # Standby framebuffer flash before loadfile so the previous
        # channel's last frame doesn't linger.
        try:
            self._mpv.send_command("loadfile", _standby_for(station), "replace")
            if self._interruptible_sleep(0.05):
                return
            self._mpv.send_command("playlist-clear")
        except Exception:
            pass

        # mpv: loop-playlist=inf so the playlist cycles forever. "set", the
        # libmpv command: "set_property" is only mpv's JSON IPC, and libmpv
        # refused it (-4, hidden at debug), so a loop channel played its
        # list once and went black (release review 2026-12-04).
        try:
            self._mpv.send_command("set", "loop-playlist", "inf")
        except Exception:
            pass
        for i, url in enumerate(urls):
            if self._stop_event.is_set():
                return
            try:
                self._mpv.send_command(
                    "loadfile", url, "replace" if i == 0 else "append",
                )
            except Exception as e:
                _log.warning("loop %s: loadfile(%s) failed: %s", net_name, url, e)

        _now_status_socket_write(
            "playing", net_name, ch_num,
            title=net_name, content_type="loop",
        )
        self._wait_for_change()
        try:    # the next channel's playlist plays once
            self._mpv.send_command("set", "loop-playlist", "no")
        except Exception:
            pass


    # ---------------- music station ----------------

    def _tune_music_station(self, station: dict) -> None:
        """Music station: enumerate-then-loop pattern. Builds an mpv
        playlist from library_entries by category + path-prefix scope,
        with cover art per track (master serves album art at
        /runtime/music_art/...). Loops the playlist until tune-away."""
        net_name = station.get("network_name", "?")
        ch_num = station.get("channel_number")
        content_dir = station.get("content_dir") or ""

        try:
            from krevon.station_manager import StationManager as _SM
            conf = _SM().server_conf or {}
        except Exception:
            conf = {}

        tracks = self._enumerate_music_tracks(
            content_dir=content_dir, conf=conf,
        )
        if not tracks:
            _log.warning("music station %s: no tracks found — idling", net_name)
            self._wait_for_change()
            return

        _log.info("music station %s: %d tracks loaded", net_name, len(tracks))

        # Shuffle + load. play_file_list shape: each entry is either
        # a path string OR (path, cover_url) tuple.
        import random
        random.shuffle(tracks)
        try:
            # Clear the framebuffer to standby BEFORE loading the
            # audio playlist (otherwise the previous channel's last
            # video frame stays painted until the first cover-art
            # frame arrives).
            self._mpv.send_command("loadfile", _standby_for(station), "replace")
            # Interruptible so a fast flip doesn't burn 50ms here.
            if self._interruptible_sleep(0.05):
                return
            self._mpv.send_command("playlist-clear")
        except Exception:
            pass
        for i, item in enumerate(tracks):
            # Bail mid-build if user already tuned away — no point
            # appending 17 more tracks to a playlist they won't see.
            if self._has_pending() or self._stop_event.is_set():
                return
            if isinstance(item, tuple):
                file_path, cover = item
            else:
                file_path, cover = item, None
            mode = "replace" if i == 0 else "append"
            try:
                if cover:
                    self._mpv.send_command(
                        "loadfile", file_path, mode,
                        f"cover-art-file={cover}",
                    )
                else:
                    self._mpv.send_command("loadfile", file_path, mode)
            except Exception as e:
                _log.debug("loadfile %s raised: %s", file_path, e)

        # Loop the playlist forever. Music channels stay on until
        # the user tunes away.
        try:
            self._mpv.mpv["loop-playlist"] = "inf"
        except Exception as e:
            _log.debug("set loop-playlist raised: %s", e)

        # Music OSD: artist + title + album from track tags.
        try:
            self._mpv.mpv["osd-level"] = 1
            self._mpv.mpv["osd-msg1"] = (
                "${?metadata/by-key/artist:${metadata/by-key/artist}\\n}"
                "${media-title}"
                "${?metadata/by-key/album:\\n${metadata/by-key/album}}"
            )
            self._mpv.mpv["osd-align-x"] = "left"
            self._mpv.mpv["osd-align-y"] = "bottom"
        except Exception as e:
            _log.debug("music OSD setup raised: %s", e)

        _now_status_socket_write(
            "playing", net_name, ch_num, content_type="music",
        )

        # Wait for tune-away.
        self._wait_for_change()

        # Restore default OSD settings for the next channel so we
        # don't leak the bottom-left music overlay onto a TV channel.
        try:
            self._mpv.mpv["osd-msg1"] = ""
            self._mpv.mpv["osd-align-x"] = "right"
            self._mpv.mpv["osd-align-y"] = "top"
        except Exception:
            pass
        try:
            self._mpv.mpv["loop-playlist"] = "no"
        except Exception:
            pass

    # ---------------- streaming (live HLS / direct URL) ----------------

    def _tune_streaming_station(self, station: dict) -> None:
        """Play a ``network_type='streaming'`` station — list of live
        HLS / HTTP video URLs from the station's ``streams`` array.

        Mirrors the legacy Linux player's
        ``LiquidManager._build_stream_point`` + ``StationPlayer.play_slot``
        flow: enumerate every stream URL into an mpv playlist, set
        ``loop-playlist=inf`` so we cycle forever (live URLs never
        advance; finite mp4s in the list cycle through). The Mac
        player's ``loadStreamingChannel`` plays only the first usable
        URL — same effect when the first entry is a live source, and
        for mixed live+finite lists Linux's cycle-all matches the
        intent of the streamy.json template.

        Station config shape:
          {
              "network_type": "streaming",
              "streams": [
                  {"url": "...m3u8", "duration": 30, "title": "..."},
                  ...
              ]
          }
        """
        net_name = station.get("network_name", "?")
        ch_num = station.get("channel_number")
        streams = station.get("streams") or []

        # Filter to entries with a non-empty url. Mac picks first
        # non-empty; we keep the order but drop empties so a misconfig
        # doesn't wedge the playlist.
        urls = [s.get("url") or "" for s in streams if isinstance(s, dict)]
        urls = [u for u in urls if u]

        if not urls:
            _log.warning(
                "streaming station %s (ch %s): no usable streams[].url "
                "entries — idling", net_name, ch_num,
            )
            try:
                self._mpv.send_command("stop")
            except Exception:
                pass
            _now_status_socket_write(
                "playing", net_name, ch_num,
                title="(no stream URLs configured)",
            )
            self._wait_for_change()
            return

        _log.info(
            "streaming station %s (ch %s): %d stream URL(s) loaded",
            net_name, ch_num, len(urls),
        )

        # Clear the framebuffer to standby first — HLS segments may
        # take a beat to arrive, and we don't want the previous
        # channel's last frame painted while mpv buffers.
        try:
            self._mpv.send_command("loadfile", _standby_for(station), "replace")
            if self._interruptible_sleep(0.05):
                return
            self._mpv.send_command("playlist-clear")
        except Exception:
            pass

        # Append every stream URL. mpv handles http/https + m3u8
        # natively via ffmpeg; no special demuxer setup needed.
        for i, url in enumerate(urls):
            if self._has_pending() or self._stop_event.is_set():
                return
            mode = "replace" if i == 0 else "append"
            try:
                self._mpv.send_command("loadfile", url, mode)
            except Exception as e:
                _log.debug("loadfile %s raised: %s", url, e)

        # Loop forever — finite entries cycle, live entries naturally
        # never advance. Single-entry playlists also benefit (replays
        # the one URL until tune-away).
        try:
            self._mpv.mpv["loop-playlist"] = "inf"
        except Exception as e:
            _log.debug("set loop-playlist raised: %s", e)

        # Title for the now-playing OSD: use the first stream's title
        # if present, else the network long-name, else network_name.
        title = ""
        if streams and isinstance(streams[0], dict):
            title = streams[0].get("title") or ""
        if not title:
            title = station.get("network_long_name") or net_name
        _now_status_socket_write(
            "playing", net_name, ch_num, content_type="streaming",
            title=title,
        )

        # Block until the user changes channel.
        self._wait_for_change()

        # Restore default loop-playlist for the next channel.
        try:
            self._mpv.mpv["loop-playlist"] = "no"
        except Exception:
            pass

    # Cache the music library scan per-content_dir for 5 min so a
    # rapid sequence of tunes to music stations doesn't re-scan the
    # whole library + rebuild every track URL on every tune. The
    # library mutates rarely and the cache evicts on every reload_data
    # via _reset_music_track_cache below.
    _music_cache: dict = {}
    _music_cache_ttl = 300.0

    def _reset_music_track_cache(self) -> None:
        self._music_cache.clear()

    def _enumerate_music_tracks(self, *, content_dir: str, conf: dict) -> list:
        """Build the (path, cover) tuple list for a music station.
        Linux Qt is always a player by definition; we resolve every
        track via the canonical-path → master HTTP URL path.
        (NFS-mode retired 2026-04-29.)"""
        from krevon.library_io import LibraryIO
        from krevon.media_path import resolve_library_path as _rlp

        # Cache hit: same content_dir, fresh enough.
        cache_key = (content_dir or "").lower()
        cached = self._music_cache.get(cache_key)
        if cached is not None:
            ts, tracks = cached
            if (time.monotonic() - ts) < self._music_cache_ttl:
                return tracks

        try:
            rows = LibraryIO().list_entries(category="music", limit=0)
        except Exception as e:
            _log.warning("library_entries lookup for music failed: %s", e)
            return []

        allowed_exts = {".mp3", ".m4a", ".flac", ".ogg", ".opus",
                        ".wav", ".aac"}

        out = []
        # Filter on canonical path. content_dir is the master-side
        # absolute path (e.g. /app/media/music/80s); we extract the
        # trailing portion below the music root via case-INSENSITIVE
        # marker search, since master library_roots may use different
        # casing.
        cd_norm = (content_dir or "").replace("\\", "/").rstrip("/")
        cd_lower = cd_norm.lower()
        marker = "/music/"
        scope = ""
        idx = cd_lower.find(marker)
        if idx >= 0:
            scope = cd_norm[idx + len(marker):].strip("/")
        # The actual stored 'path' field in library_entries uses
        # the master's library_roots casing — capture it from the
        # first matching row.
        root_basename = "music"
        for r in rows:
            p = (r.get("path") or "").lstrip("/")
            if p.startswith("/app/"):
                p = p[len("/app/"):]
            if p.startswith("media/"):
                rest = p[len("media/"):]
                parts = rest.split("/", 1)
                if parts and parts[0].lower() == "music":
                    root_basename = parts[0]
                    break
        path_prefix = f"media/{root_basename}"
        if scope:
            path_prefix += "/" + scope
        path_prefix_slash = path_prefix.rstrip("/") + "/"

        master_url = (conf.get("master_url") or "").rstrip("/")
        for r in rows:
            p = (r.get("path") or "").lstrip("/")
            if p.startswith("/app/"):
                p = p[len("/app/"):]
            if not p.startswith(path_prefix_slash) and p != path_prefix:
                continue
            ext = os.path.splitext(p)[1].lower()
            if ext and ext not in allowed_exts:
                continue
            url = _rlp(p)
            if not url:
                continue
            cover = r.get("image_url") or ""
            if cover and cover.startswith("/") and master_url:
                cover = master_url + cover
            out.append((url, cover) if cover else url)
        # Cache the result so a rapid tune-back doesn't re-scan +
        # re-build URLs for every row in a 5k-track music library.
        self._music_cache[cache_key] = (time.monotonic(), out)
        return out

    # ---------------- web channel ----------------

    def _note_show_return(self, station: Optional[dict],
                          extras: Optional[dict]) -> None:
        """A TV episode just ended / was left: the re-tune of its
        channel that follows opens THAT show's page, not the TV Shows
        start page (2026-11-21: leaving a show should return to that
        show's page). Honoured only
        for a tune of the same channel within a few seconds."""
        self._show_return = None
        uuid = (extras or {}).get("entry_uuid")
        db_path = (extras or {}).get("db_path")
        ch = (station or {}).get("channel_number")
        if not uuid or not db_path or ch is None:
            return
        try:
            import sqlite3
            con = sqlite3.connect(db_path, timeout=2)
            try:
                row = con.execute("SELECT derived_tag FROM library_entries "
                                  "WHERE uuid = ? LIMIT 1", (uuid,)).fetchone()
            finally:
                con.close()
        except Exception as e:  # noqa: BLE001
            _log.debug("show return: tag lookup failed: %s", e)
            return
        if row and row[0]:
            self._show_return = (int(ch), row[0], time.monotonic())

    def _show_page_url(self, web_url: str, ch_num) -> str:
        """The show page in place of the TV Shows start page, when an
        episode of that show was just left (see _note_show_return)."""
        ret = getattr(self, "_show_return", None)
        self._show_return = None
        if not ret or ch_num is None or int(ch_num) != ret[0] \
                or time.monotonic() - ret[2] > 15:
            return web_url
        from urllib.parse import quote, urlsplit
        path = urlsplit(web_url).path
        if not path.endswith("/tv_shows_tv.html"):
            return web_url
        base = web_url.split("?", 1)[0].rsplit("/", 1)[0]
        _log.info("back to the show page for %s", ret[1])
        return f"{base}/show_tv.html?show={quote(ret[1], safe='')}"

    def _tune_web_station(self, station: dict) -> None:
        """Show the station's web_url in the QML WebEngineView.
        Pauses libmpv first so the web page doesn't compete with
        a stale video frame underneath."""
        net_name = station.get("network_name", "?")
        ch_num = station.get("channel_number")
        web_url = station.get("web_url")
        # The music channel keeps mpv alive UNDER the WebView (audio-
        # only; the page drives it via /player/music/*). Everything
        # else just needs mpv stopped. Flagged by `web_app: "music"`
        # in the station conf.
        is_music = (station.get("web_app") == "music")

        if not web_url:
            _log.warning("web station %s has no web_url — idling", net_name)
            self._wait_for_change()
            return

        # Resolve relative URLs against the PLAYER's own URL
        # (localhost:server_port), not the master URL. This is
        # critical for pages that make same-origin API calls back to
        # the player — PPV's play_file, anything that needs
        # /player/status, etc. The player's /static/* route proxies
        # from master, so the page CONTENT still comes from master,
        # but window.location.host = localhost = this player. All
        # relative fetch() in the page hit the player directly,
        # no CORS gymnastics needed.
        #
        # Lets station configs use `web_url: "/static/ppv/ppv.html"`
        # instead of hardcoding host+port — survives port changes
        # without per-station edits.
        if web_url.startswith("/"):
            try:
                conf = StationManager().server_conf or {}
            except Exception:
                conf = {}
            player_port = listen_port.port(conf)
            web_url = f"http://localhost:{player_port}{web_url}"

        web_url = self._show_page_url(web_url, ch_num)

        # Auto-inject ?channel=N so pages can know which channel they
        # were tuned for without a separate API roundtrip. Pages that
        # don't care just ignore it. Operator-supplied channel= in the
        # station config wins.
        if ch_num is not None and "channel=" not in web_url:
            sep = "&" if "?" in web_url else "?"
            web_url = f"{web_url}{sep}channel={ch_num}"

        if self._web_bridge is None:
            _log.warning("web station %s but no WebViewBridge available — "
                         "idling", net_name)
            self._wait_for_change()
            return

        # A channel that belongs to an installed add-on: its helper
        # runs for as long as the channel is tuned, and may hand the
        # page a few query parameters (krevon/addons.py). None for
        # every other web station.
        helper = None
        try:
            from krevon import addons
            if addons.registry():
                try:
                    conf = StationManager().server_conf or {}
                except Exception:
                    conf = {}
                helper = addons.registry().web_channel_session(station, conf)
        except Exception as e:  # noqa: BLE001
            _log.warning("add-on helper for %s unavailable: %s", net_name, e)
            helper = None
        if helper is not None:
            from urllib.parse import quote, urlencode
            extra = urlencode(helper.page_params(), quote_via=quote)
            if extra:
                web_url += ("&" if "?" in web_url else "?") + extra

        # Stop libmpv so its rendering thread isn't producing frames
        # nobody can see (web view covers it). Same belt-and-
        # suspenders pattern as the SDL2 attempt.
        try:
            self._mpv.send_command("stop")
        except Exception:
            pass

        _log.info("web station %s (ch %s) → %s", net_name, ch_num, web_url)

        # Set URL + show via the WebViewBridge. Bridge signals fire
        # cross-thread cleanly — the slot runs on the GUI thread
        # where the QML item lives. (QTimer.singleShot from a non-
        # Qt thread proved unreliable; signals are the canonical
        # cross-thread Qt mechanism.)
        from PySide6.QtCore import QUrl
        self._web_bridge.request_load_url.emit(QUrl(web_url))
        self._web_bridge.request_set_visible.emit(True)

        # web_inject_js orchestration — same shape as the Mac
        # WebChannelView.Coordinator + legacy Linux WebRender. After
        # web_inject_delay ms (default 3s if omitted, matches legacy)
        # run the user's JS wrapped in an IIFE; if it returns truthy
        # the bridge transitions to a periodic re-poll every
        # web_inject_poll ms (default 30s). Falsy → retry every 2s
        # up to 15 times. Used by stations like weather.com/retro
        # whose splash screen needs a programmatic Start-button click.
        custom_js = (station.get("web_inject_js") or "").strip()
        if custom_js:
            inject_delay = int(station.get("web_inject_delay") or 3000)
            inject_poll = int(station.get("web_inject_poll") or 30000)
            self._web_bridge.request_schedule_inject.emit(
                custom_js, inject_delay, inject_poll,
            )

        _now_status_socket_write(
            "playing", net_name, ch_num,
            title=net_name, content_type="web",
        )

        if helper is not None:
            helper.start()

        # Block waiting for tune-away. While here, drain web_key
        # commands (forwarded keystrokes from the iOS Remote / web
        # Remote) into the WebEngineView via JS injection. 30ms tick
        # for human-perceptible responsiveness on rapid flips.
        self._pending_web_keys.clear()   # no stale keys from the last page
        try:
            while not self._stop_event.is_set():
                ctrl = self._drain_api_queue()
                if ctrl == "exit":
                    # Honor exit immediately — earlier this branch
                    # discarded the return and the player would only
                    # quit on the NEXT channel change. Caught by code
                    # review 2026-05-03.
                    self._stop_event.set()
                    break
                self._drain_channel_socket()
                if self._has_pending():
                    break
                while self._pending_web_keys:
                    self._dispatch_web_key(self._pending_web_keys.popleft())
                if helper is not None:
                    helper.poll()
                time.sleep(0.03)
        finally:
            # An add-on's helper never outlives the channel — whatever
            # it put on screen goes with it, Krevon is back in front.
            if helper is not None:
                helper.stop()

        # Tune-away: hide + cancel any pending inject timers + set
        # about:blank via bridge. Order matters: cancel inject FIRST
        # so a stale 2s-retry / 30s-poll doesn't fire JS into the
        # blank page; then hide so the next channel's content
        # (video / next web page) isn't briefly painted UNDER a still-
        # visible webview. Use BlockingQueuedConnection-style wait via
        # a quick spin instead of a fixed sleep — at fast channel-
        # flip rates (1 channel/sec the user expects), every blocking
        # ms hurts. We spin for up to 80ms checking a flag the bridge
        # sets in its slot; bail early as soon as visible=False
        # lands. Also bail if a NEW channel-change arrives.
        # Music channel: stop audio on tune-away so it doesn't bleed
        # into the next channel (mpv was left playing under the UI).
        if is_music:
            try:
                self._mpv.send_command("stop")
                self._mpv.send_command("playlist-clear")
            except Exception:
                pass
        self._web_bridge.request_cancel_inject.emit()
        self._web_bridge.request_set_visible.emit(False)
        self._web_bridge.request_load_url.emit(QUrl("about:blank"))
        # 80ms cap; usually drains in ~10-20ms.
        for _ in range(8):
            if self._has_pending() or self._stop_event.is_set():
                break
            time.sleep(0.01)

    def _dispatch_web_key(self, key: str) -> None:
        """Forward a key press into the WebEngineView's page via
        JavaScript dispatchEvent. Used by Remote / iOS forwarding."""
        if not self._web_bridge:
            return
        safe = key.replace("\\", "\\\\").replace("'", "\\'")
        js = (
            f"document.dispatchEvent(new KeyboardEvent('keydown', "
            f"{{ key: '{safe}', bubbles: true }}));"
        )
        self._web_bridge.request_run_javascript.emit(js)

    # ---------------- guide channel ----------------

    # Bump this when the guide_frame.html / guide.css change in a way
    # we want to force a webview cache miss for. WKWebView ignores
    # Cache-Control on master's static; QtWebEngine is reportedly
    # better-behaved but we belt-and-suspenders the cache-bust like the
    # Mac player does for games_tv_browse.html.
    _GUIDE_CACHE_BUST = "qtphase15"

    def _tune_guide_station(self, station: dict) -> None:
        """Show the master's polished web guide
        (``/static/guide_frame.html``) inside our QML WebEngineView.

        This is the Phase 6 surface. Replaces the Tk guide window the
        player used to draw (since removed). Reasons for using the master's HTML
        guide rather than a native QML port:

          * The HTML guide is already the most-polished surface — it
            got the portal-v2 12-hour format, horizontal scroll, genre
            coloring, and 60s auto-advance during the 2026-04-23 pass.
          * The webview infrastructure (Phase 4) already handles the
            "stop libmpv → set URL → show webView → block until tune-
            away → hide" lifecycle. Guide is a thin wrapper around it.
          * Future visual polish lands on master and applies to every
            client (web portal, Linux Qt, eventually Mac) via one diff.

        Audio: handled inside the page itself, NOT here. The shared
        ``guide_channel.html`` has an HTML5 ``<audio>`` element that
        ``guide_channel.js:applyGuideAudioConfig()`` drives from
        ``confs/guide.json``'s ``play_sound`` + ``sound_to_play``
        keys. ``QtWebEngine`` autoplay is unblocked via
        ``settings.playbackRequiresUserGesture: false`` in
        ``Player.qml`` so the page can start the track on its own
        without a user gesture. No tuner-side libmpv wiring needed.

        Navigation: the user changes channel away with the standard
        remote / channel-up / direct-tune. The guide page itself
        supports postMessage 'guide-nav' for parent-driven Back / Now
        / Forward, but standalone there's no parent — so the user just
        sees the live "Now" view that auto-advances every 60s. v1 is
        intentionally read-only; arrow-key forward/back nav is a polish
        item for a follow-up.
        """
        net_name = station.get("network_name", "?")
        ch_num = station.get("channel_number")

        if self._web_bridge is None:
            _log.warning("guide station %s but no WebViewBridge available "
                         "— idling", net_name)
            self._mpv.send_command("stop")
            self._wait_for_change()
            return

        # Build URL: prefer the master's address (so HTTP-mode players
        # served by a remote master always render the same guide their
        # master serves). Fall back to the local server (standalone
        # mode where this player IS the master).
        try:
            from krevon.station_manager import StationManager as _SM
            conf = _SM().server_conf or {}
        except Exception:
            conf = {}
        master_url = (conf.get("master_url") or "").rstrip("/")
        if not master_url:
            port = listen_port.port(conf)
            master_url = f"http://127.0.0.1:{port}"

        # NOTE: NOT guide_frame.html (that's the portal-admin grid).
        # guide_channel.html is the on-TV cable-style guide that
        # mirrors the Mac GuideView.swift (and the old Tk guide's)
        # visual: rotating promo top-half + auto-scrolling per-
        # station schedule grid bottom-half.
        url = (
            f"{master_url}/static/guide_channel.html"
            f"?v={self._GUIDE_CACHE_BUST}"
        )
        # Per-box hidden channels → pass as a `disabled` query param
        # so guide_channel.js can filter them out of the grid. The
        # guide is master-served (its schedule data must come from
        # master's live DB), so the page can't cross-origin-fetch
        # this player's local hide list — the param rides the
        # same-origin page URL instead. Mirrors the Mac player's
        # guideChannelURL() approach. See
        # backlog/per_player_channel_pin_gates.md.
        try:
            from krevon import player_settings_store
            _disabled = sorted(set(player_settings_store.get_disabled_channels()))
            if _disabled:
                url += "&disabled=" + ",".join(str(c) for c in _disabled)
        except Exception as e:  # noqa: BLE001
            _log.debug("guide disabled-channel param skipped: %s", e)

        # Stop libmpv first — same belt-and-suspenders as
        # _tune_web_station so a stale frame doesn't briefly flash
        # under the webView during fade-in.
        try:
            self._mpv.send_command("stop")
        except Exception:
            pass

        _log.info("guide station %s (ch %s) → %s", net_name, ch_num, url)

        from PySide6.QtCore import QUrl
        self._web_bridge.request_load_url.emit(QUrl(url))
        self._web_bridge.request_set_visible.emit(True)

        _now_status_socket_write(
            "playing", net_name, ch_num,
            title="Guide", content_type="guide",
        )
        # Nothing plays under the guide: the place for the "your server
        # has an update" card, until it is dismissed (2026-11-30).
        try:
            from krevon.qt.server_notice import ServerNotice
            ServerNotice.shared().show("guide")
        except Exception as e:  # noqa: BLE001
            _log.debug("server notice on the guide failed: %s", e)

        # Same wait + drain pattern as _tune_web_station so iOS Remote
        # / web Remote keystrokes forwarded mid-guide get into the
        # page (lets a future "press right arrow to scrub forward
        # 2hrs" work without further plumbing).
        self._pending_web_keys.clear()   # no stale keys from the last page
        while not self._stop_event.is_set():
            ctrl = self._drain_api_queue()
            if ctrl == "exit":
                self._stop_event.set()
                break
            self._drain_channel_socket()
            if self._has_pending():
                break
            while self._pending_web_keys:
                self._dispatch_web_key(self._pending_web_keys.popleft())
            time.sleep(0.03)

        # Tune-away cleanup — same pattern + same 80ms cap as
        # _tune_web_station.
        try:
            from krevon.qt.server_notice import ServerNotice
            ServerNotice.shared().hide("guide")
        except Exception:  # noqa: BLE001
            pass
        self._web_bridge.request_set_visible.emit(False)
        self._web_bridge.request_load_url.emit(QUrl("about:blank"))
        for _ in range(8):
            if self._has_pending() or self._stop_event.is_set():
                break
            time.sleep(0.01)

    # ---------------- emulator (game) channel ----------------

    # Default libretro core .so per system. Aligned with the Mac
    # player so save states are portable. Krevon ships no core: the
    # user installs one (distribution package, or the on-TV menu
    # downloads it from the libretro buildbot). snes9x is
    # non-commercial — we use bsnes-mercury-performance (GPL-3.0)
    # instead. Genesis Plus GX is non-commercial — we use picodrive
    # instead, but note picodrive's own licence is ALSO
    # non-commercial (its COPYING: may not be sold or used in a
    # commercial product; libretro files it under "MAME"), not
    # LGPL/GPL as this comment used to say. The other five are
    # GPL-2.0 / GPL-3.0 / MPL-2.0. See THIRD_PARTY_NOTICES.md.
    # Save the high-end Genesis cores for a future "advanced
    # operators can override per station" pass.
    _EMU_CORE_FOR_SYSTEM = {
        "nes":     "nestopia_libretro.so",
        "snes":    "bsnes_mercury_performance_libretro.so",
        "genesis": "picodrive_libretro.so",
        "gba":     "mgba_libretro.so",
        "gb":      "gambatte_libretro.so",
        "n64":     "mupen64plus_next_libretro.so",
        "ps1":     "pcsx_rearmed_libretro.so",
    }
    # apt package names for the install hint when a core's .so isn't
    # found. Most map by `libretro-<system>`; SNES + Genesis differ
    # because we deliberately picked commercial-safe cores.
    _EMU_CORE_APT_PACKAGE = {
        "nes":     "libretro-nestopia",
        "snes":    "libretro-bsnes-mercury-performance",
        "genesis": "libretro-picodrive",
        "gba":     "libretro-mgba",
        "gb":      "libretro-gambatte",
        "n64":     "libretro-mupen64plus-next",
        "ps1":     "libretro-pcsx-rearmed",
    }
    # Default libretro core search path, per platform. On Linux, in
    # priority order:
    #   1. $KREVON_LIBRETRO_DIR — set by the snap launcher to the
    #      bundled libretro dir under $SNAP/usr/lib/.../libretro
    #      so a snap install resolves cores from its own payload
    #      regardless of what's installed on the host.
    #   2. System apt locations — for repo / deb installs.
    #   3. RetroArch's per-user dir — for users who manage cores
    #      via the RetroArch desktop app.
    # Centralized in platform_compat so settings_bridge's installer
    # writes to the same dir this resolver reads (they MUST agree).
    _EMU_CORE_SEARCH_DIRS = platform_compat.libretro_core_search_dirs()

    def _resolve_libretro_core(self, system: str,
                               override: Optional[str] = None) -> Optional[str]:
        fname = None
        if override:
            # The station's emulator_core comes from synced config and the
            # file is loaded with CDLL: only a bare core name is allowed
            # (no folders, no "..", no absolute path).
            fname = _libretro_core_file(override)
            if fname is None:
                _log.warning("emulator: ignoring station core %r (not a "
                             "libretro core name)", override)
        if fname is None:
            fname = _libretro_core_file(
                self._EMU_CORE_FOR_SYSTEM.get(system.lower()) or "")
        if not fname:
            return None
        for d in self._EMU_CORE_SEARCH_DIRS:
            if not d:
                continue
            p = _core_path_in(d, fname)
            if p and os.path.isfile(p):
                return p
        return None

    def _tune_emulator_station(self, station: dict) -> None:
        """Bring up an embedded libretro core for an emulator
        channel. Phase 5 surface — minimum viable: load core, fetch
        ROM via existing HTTP-mode-aware libretro_rom_fetch helper,
        load game, attach to LibretroItem, show. Audio + input wiring
        come in subsequent commits."""
        net_name = station.get("network_name", "?")
        ch_num = station.get("channel_number")

        if self._libretro_item is None:
            _log.warning("emulator station %s but no LibretroItem — idling",
                         net_name)
            self._wait_for_change()
            return

        system = (station.get("emulator_system") or "nes").lower()
        core_override = station.get("emulator_core")
        # Fallback chain when emulator_rom_dir isn't set on the station:
        #   1. operator's library_roots.games / <system>
        #   2. legacy /app/media/games/<system> (lowercase) — only
        #      survives for backward-compat on installs that have
        #      symlinks from the old layout
        # Reading library_roots from server_conf honors whatever the
        # operator actually has on disk (e.g. "Games" capitalized,
        # custom mount path) instead of assuming /app/media/games.
        fallback_root = None
        try:
            from krevon.station_manager import StationManager
            roots = (StationManager().server_conf or {}).get("library_roots") or {}
            games_root = roots.get("games")
            if games_root:
                import os as _os
                fallback_root = _os.path.join(games_root, system)
        except Exception:
            pass
        rom_dir = (station.get("emulator_rom_dir")
                   or fallback_root
                   or f"/app/media/games/{system}")
        specific_rom = station.get("emulator_rom")

        if not specific_rom:
            _log.error("emulator station %s has no emulator_rom — idling",
                       net_name)
            self._wait_for_change()
            return

        # Resolve URL via media_path so HTTP-mode auth path applies
        # (returns the master /media/stream URL when in HTTP mode,
        # local path otherwise).
        try:
            from krevon.media_path import resolve_library_path
            if rom_dir:
                rom_dir = resolve_library_path(rom_dir)
            if not (specific_rom.startswith("http://")
                    or specific_rom.startswith("https://")):
                specific_rom = resolve_library_path(specific_rom)
        except Exception:
            pass

        if rom_dir and not (
            specific_rom.startswith("http://")
            or specific_rom.startswith("https://")
            or os.path.isabs(specific_rom)
        ):
            if rom_dir.startswith("http://") or rom_dir.startswith("https://"):
                specific_rom = rom_dir.rstrip("/") + "/" + specific_rom
            else:
                specific_rom = os.path.join(rom_dir, specific_rom)

        # Materialize URL → local path via the existing fetch+cache.
        local_rom = specific_rom
        if specific_rom.startswith("http://") or specific_rom.startswith("https://"):
            try:
                from krevon.libretro_rom_fetch import fetch_rom
                _conf = StationManager().server_conf or {}
                _secret = (_conf.get("cached_media_secret") or "").strip()
                if not _secret:
                    # server_conf['cached_media_secret'] is refreshed
                    # in the SEPARATE FastAPI process; the tuner runs
                    # in the GUI process where it's empty — so the
                    # ROM fetch went out unauthenticated and master
                    # 401'd (regular mpv playback has this same
                    # fallback, which is why commercials worked but
                    # game ROMs didn't). Cross-process source of
                    # truth = runtime/media_secret.txt, parsed
                    # correctly (URL\nsecret) by _load_cached.
                    try:
                        from krevon.media_secret_refresh import _load_cached
                        _secret = (_load_cached()[1] or "").strip()
                    except Exception:  # noqa: BLE001
                        _secret = ""
                fetched = fetch_rom(specific_rom, _secret or None)
                if not fetched:
                    _log.error("emulator: failed to fetch ROM %s", specific_rom)
                    self._wait_for_change()
                    return
                local_rom = fetched
            except Exception as e:
                _log.error("emulator: ROM fetch error: %s", e)
                self._wait_for_change()
                return

        # Transparent ZIP extraction. Libretro convention: frontend
        # extracts archives, cores receive the inner ROM path. Cores
        # like bsnes-mercury-performance and mesen-s "load" .zip
        # files successfully but render empty frames — they expect
        # the raw .smc/.sfc/etc inside.
        if local_rom and local_rom.lower().endswith(".zip"):
            try:
                from krevon.libretro_zip_extract import extract_if_zip
                extracted = extract_if_zip(local_rom)
                if not extracted:
                    _log.error("emulator: ZIP extraction failed for %s",
                               local_rom)
                    self._wait_for_change()
                    return
                local_rom = extracted
            except Exception as e:
                _log.error("emulator: ZIP extract error: %s", e)
                self._wait_for_change()
                return

        core_path = self._resolve_libretro_core(system, core_override)
        if not core_path:
            pkg = self._EMU_CORE_APT_PACKAGE.get(system.lower(),
                                                 f"libretro-{system}")
            _log.error(
                "emulator: libretro core for system %s not found. "
                "Install via: sudo apt install %s",
                system, pkg,
            )
            self._wait_for_change()
            return

        # Stop libmpv + hide other layers BEFORE bringing up libretro.
        try:
            self._mpv.send_command("stop")
        except Exception:
            pass
        if self._web_bridge is not None:
            from PySide6.QtCore import QUrl
            self._web_bridge.request_set_visible.emit(False)
            self._web_bridge.request_load_url.emit(QUrl("about:blank"))

        # Build the core. Each tune-in spins a fresh LibretroCore;
        # tune-away tears it down + frees the .so handle.
        from krevon.libretro_core import LibretroCore
        core = LibretroCore()
        # `emulator_persist_state` defaults to false (Mac parity, see
        # station_config_schema.json). When true, the libretro full
        # save-state is captured on tune-out and restored on tune-in
        # — useful for arcade-attract style "resume where you left
        # off mid-level" use cases, but inauthentic vs. real console
        # behavior. Battery-backed SRAM is the canonical save channel
        # and ALWAYS persists, independent of this flag.
        persist_state = bool(station.get("emulator_persist_state"))
        try:
            core.load_core(core_path)
            core.load_game(local_rom)
            # SRAM restore MUST happen after retro_load_game (when
            # the memory region exists) and before start() / first
            # retro_run (which would clobber the file with an empty
            # in-core SRAM). Always on — every cartridge had a
            # battery in real life.
            core.restore_sram_from_default_path()
            if persist_state:
                core.restore_state_from_default_path()
        except Exception as e:
            _log.error("emulator: load failed: %s", e)
            try: core.terminate()
            except Exception: pass
            self._wait_for_change()
            return

        # Attach to renderer + show the QML item via cross-thread
        # signal (tuner is on a worker thread; setProperty must run
        # on GUI thread).
        self._libretro_core = core
        try:
            self._libretro_item.set_core(core)
            self._libretro_item.request_set_visible.emit(True)
        except Exception as e:
            _log.warning("LibretroItem attach raised: %s", e)

        _now_status_socket_write(
            "playing", net_name, ch_num,
            title=os.path.basename(local_rom),
            content_type="emulator",
        )

        # Wire SDL2 → libretro input. Singleton with a daemon pump
        # thread; first emulator tune-in initialises SDL + spawns the
        # thread, subsequent tune-ins reuse it.
        try:
            from krevon.qt.libretro_input import get_input_provider
            provider = get_input_provider()
            if provider.start():
                core.set_input_provider(provider.input_state)
                # Reset combo: START+SELECT held 2s. Closure captures
                # the live core ref; we clear the handler in the
                # tune-out cleanup so it can't outlive the core.
                def _on_reset_combo(port: int) -> None:
                    try:
                        core.reset()
                        _log.info(
                            "emulator: reset fired by combo (port %d)",
                            port,
                        )
                    except Exception as ex:
                        _log.warning(
                            "emulator: reset on combo raised: %s", ex
                        )
                provider.set_reset_handler(_on_reset_combo)
            else:
                _log.warning(
                    "input: SDL2 unavailable; emulator runs with no input"
                )
        except Exception as e:
            _log.warning("input provider wiring raised: %s", e)

        # Wire SDL2 audio sink. Per-session — opens the default audio
        # device at the core's reported sample rate, queues PCM bytes
        # via the libretro audio_consumer callback. Silent (mute > no
        # game) if SDL audio init fails.
        audio = None
        try:
            from krevon.qt.libretro_audio_qt import LibretroAudio
            av = core.system_av_info()
            sample_rate = int(av.timing.sample_rate) if av else 48000
            audio = LibretroAudio()
            if audio.start(sample_rate=sample_rate):
                core.set_audio_consumer(audio.queue)
            else:
                audio = None  # start failed; leave consumer unset
        except Exception as e:
            _log.warning("audio wiring raised: %s", e)
            audio = None

        # Spin the core's run thread.
        core.start()
        _log.info("emulator session up: system=%s core=%s rom=%s",
                  system, os.path.basename(core_path),
                  os.path.basename(local_rom))

        # Drive Qt repaint at the libretro framerate. Without this,
        # the QQuickFramebufferObject only paints when update() is
        # called — and Qt has no idea libretro produced a new frame.
        # Background thread emits the LibretroItem's frame_swap_signal
        # at ~60Hz; the signal's GUI-thread slot triggers
        # QQuickFramebufferObject.update().
        repaint_stop = threading.Event()
        def _repaint_pump():
            target_fps = 60.0
            try:
                av = core.system_av_info()
                if av is not None and av.timing.fps > 0:
                    target_fps = float(av.timing.fps)
            except Exception:
                pass
            period = 1.0 / target_fps
            while not repaint_stop.is_set():
                try:
                    self._libretro_item.frame_swap_signal.emit()
                except Exception:
                    pass
                time.sleep(period)
        repaint_thread = threading.Thread(
            target=_repaint_pump, name="Krevon-Libretro-Repaint", daemon=True,
        )
        repaint_thread.start()

        # Block until tune-away.
        self._wait_for_change()
        repaint_stop.set()

        # Tune-away cleanup. Persist SRAM first (battery-backed
        # cartridge save — always on). Full save-state only if the
        # station opted in via emulator_persist_state.
        try:
            core.save_sram_to_default_path()
        except Exception as e:
            _log.warning("emulator: save_sram on tune_out: %s", e)
        if persist_state:
            try:
                core.save_state_to_default_path()
            except Exception as e:
                _log.warning("emulator: save_state on tune_out: %s", e)
        try:
            self._libretro_item.request_set_visible.emit(False)
            self._libretro_item.set_core(None)
        except Exception:
            pass
        try:
            core.stop()
            core.terminate()
        except Exception as e:
            _log.warning("emulator: terminate raised: %s", e)
        if audio is not None:
            try:
                audio.stop()
            except Exception as e:
                _log.warning("emulator: audio stop raised: %s", e)
        # Clear the reset-combo handler so its closure stops holding
        # the (now-terminated) core reference.
        try:
            from krevon.qt.libretro_input import get_input_provider
            get_input_provider().set_reset_handler(None)
        except Exception as e:
            _log.warning("emulator: reset handler clear raised: %s", e)
        self._libretro_core = None
        _log.info("emulator session torn down")

    # ---------------- PPV play_and_wait ----------------

    def _play_and_wait(self, file_path: str, content_type: Optional[str],
                       station: dict,
                       sidecar_subs: Optional[list] = None,
                       extras: Optional[dict] = None) -> None:
        """Single-file blocking playback. Used by PPV (movies the user
        rented from the PPV browse channel). Mirrors the legacy
        StationPlayer.play_and_wait shape:

          1. Resolve file_path via media_path (HTTP-mode aware)
          2. mpv loadfile (at the saved spot when resuming), played
             once
          3. Track wall-clock start so PPV credit refund can fire if
             the user bails within the grace window
          4. Block until a channel change or the end of the movie
             (→ back to the PPV channel), saving the spot as it plays
          5. On exit: PPVCreditIO.finalize_watch with elapsed time so
             the master's credit ledger applies grace-period refund
             logic
        """
        if not file_path:
            _log.warning("play_and_wait called with empty file_path")
            return

        # Resolve HTTP-mode URL or local path.
        try:
            from krevon.media_path import resolve_library_path
            url = resolve_library_path(file_path)
        except Exception:
            url = file_path

        net_name = station.get("network_name", "?") if station else "?"
        ch_num = station.get("channel_number") if station else None
        _log.info("play_and_wait[%s ch%s, type=%s]: %s",
                  net_name, ch_num, content_type, url)

        is_ppv = (content_type == "ppv")
        # Resume offset (TV Shows native playback). Passed as a loadfile
        # `start=` option so mpv begins at the saved position from the
        # FIRST byte read — the same race-free pattern _play_entry uses
        # for live-TV join-in-progress (a post-load seek can land at
        # frame 0 over HTTP before the index is read).
        try:
            resume = float((extras or {}).get("resume_seconds") or 0)
        except (TypeError, ValueError):
            resume = 0.0
        try:
            # A rented PPV movie always plays from the beginning. Reset
            # mpv's `start` PROPERTY first: play() sets it globally for
            # standard stations (a live-schedule offset) and on mpv 0.38+
            # that's a sticky property, so a bare loadfile here would
            # inherit the previous channel's offset and seek the movie
            # ~27 min in, paused-at-load (a Windows test PC, 2026-06-24).
            # "none" = natural start. (Do NOT pass start= as a loadfile
            # arg: 0.38+ reads the 3rd positional as the insertion INDEX.)
            try:
                self._mpv.mpv["start"] = "none"
            except Exception:  # noqa: BLE001
                pass
            self._mpv.send_command("playlist-clear")
            # A paused previous file must not leave this one paused —
            # mpv's `pause` survives loadfile (see MpvItem.play).
            try:
                self._mpv.mpv.pause = False
            except Exception:  # noqa: BLE001
                pass
            # PPV resumes too (2026-10-10: a paused rental started over
            # when the viewer came back to it).
            if resume > 0:
                _log.info("play_and_wait: resuming at %.1fs", resume)
                self._mpv.send_command("loadfile", url, "replace",
                                       f"start={resume:.3f}")
            else:
                self._mpv.send_command("loadfile", url, "replace")
            # Everything plays ONCE and returns to its web channel at the
            # end: a TV episode to its show page, a PPV rental to the PPV
            # channel (2026-10-10 — PPV used to loop until tune-
            # away; the Mac player already returned, now both do).
            self._mpv.mpv["loop-playlist"] = "no"
        except Exception as e:
            _log.warning("play_and_wait setup raised: %s", e)
            if is_ppv:
                # Charged but never played — settle it (refund) now.
                try:
                    from krevon.ppv_credit_io import PPVCreditIO
                    from urllib.parse import unquote
                    PPVCreditIO().finalize_watch(
                        unquote(os.path.basename(file_path)), 0.0)
                except Exception as e2:  # noqa: BLE001
                    _log.info("PPV finalize after failed setup: %s", e2)
            return

        # Sidecar subtitles: master's /media/subs returned URLs at
        # play_file route time; sub-add each into mpv with `cached`
        # flag (NOT `auto`) so they load but don't auto-display.
        # User opts in via the CC button (which routes through
        # /subtitles/toggle, picks first track explicitly). mpv
        # fetches each sub URL using the http-header-fields auth
        # the player already configured.
        for sub_url in (sidecar_subs or []):
            try:
                self._mpv.send_command("sub-add", sub_url, "cached")
                _log.info("[PPV] attached sidecar sub: %s", sub_url)
            except Exception as e:
                _log.debug("sub-add failed for %s: %s", sub_url, e)

        # A TV Shows episode: its show and episode, from the library.
        # A rented movie: its title. Never a raw file name.
        _shown = {}
        try:
            from krevon import now_programme as _np
            _info = None
            if content_type == "tvshow" and (extras or {}).get("entry_uuid"):
                _info = _np.for_uuid((extras or {}).get("entry_uuid"))
            _shown = _np.status_fields(_info or _np.for_path(file_path))
        except Exception:  # noqa: BLE001
            _shown = {}
        _now_status_socket_write(
            "playing", net_name, ch_num,
            # A stream URL's file name is URL-encoded ("Law%20%26%20…").
            title=_shown.get("title") or _readable_name(file_path),
            show_title=_shown.get("show_title"),
            episode_title=_shown.get("episode_title"),
            season_number=_shown.get("season_number"),
            episode_number=_shown.get("episode_number"),
            file_path=file_path,
            content_type=content_type,
            # TV Shows: the Info button's /player/info_banner route reads
            # this back to banner the PLAYING episode (show / SxxEyy /
            # title / description) instead of the schedule-based lookup.
            entry_uuid=(extras or {}).get("entry_uuid")
            if content_type == "tvshow" else None,
        )

        play_started_at = time.monotonic()
        if is_ppv:
            # A player that dies mid-rental settles it on the next run
            # (refund if it was back within the grace period).
            try:
                from krevon.ppv_credit_io import PPVCreditIO
                from urllib.parse import unquote
                PPVCreditIO().note_playback_started(
                    unquote(os.path.basename(file_path)))
            except Exception as e:  # noqa: BLE001
                _log.info("PPV rental marker not written: %s", e)

        # Block until tune-away. PPV: the user pressing PPV-back on the
        # iOS / web Remote arrives as a tune command. One-shot entries
        # (TV Shows) ALSO return when the episode ends (mpv eof), which
        # injects a re-tune to the originating channel so the player
        # lands back on the web page instead of a black frame.
        self._od_begin(url, resume)
        if is_ppv:
            self._wait_for_ppv_end(station, play_started_at, extras)
        else:
            self._wait_for_change_or_eof(station, play_started_at, extras)
            self._note_show_return(station, extras)

        # Clean up loop-playlist so the next channel doesn't inherit it.
        try:
            self._mpv.mpv["loop-playlist"] = "no"
        except Exception:
            pass

        # PPV refund hook: only fires for content_type == "ppv".
        if content_type == "ppv":
            elapsed = time.monotonic() - play_started_at
            try:
                from krevon.ppv_credit_io import PPVCreditIO
                # In master-direct HTTP mode, file_path is a URL like
                # http://master/media/stream/.../Ginger%5BYTS%5D.mp4 —
                # os.path.basename keeps the %5B / %5D escapes. But
                # master's purchase row stored the DECODED filename
                # (Ginger[YTS].mp4) when /ppv/credits/try-purchase fired.
                # Without unquote, finalize_watch's filename lookup
                # never matches the row, refund silently skipped.
                # Caught 2026-05-01 with diagnostic prints.
                from urllib.parse import unquote
                fname = unquote(os.path.basename(file_path))
                PPVCreditIO().finalize_watch(fname, elapsed)
            except Exception as e:
                _log.warning("PPV finalize_watch raised: %s", e)

    # ---- dropped streams (on-demand TV episodes + PPV movies) ----
    #
    # When the master goes away mid-file, mpv retries for ~10 s, plays
    # out what it buffered (minutes), then goes idle exactly as at the
    # real end. Taken at its word, the episode was marked watched and
    # the Up Next card rolled in mid-episode (2026-11-21, Mac and Linux;
    # expected: pause while the connection is down, then continue the
    # episode). An end well short of the file's length is a dropped
    # stream: nothing is marked, the player waits for the master and
    # carries on.
    _OD_CUT_SHORT_S = 45.0
    _OD_MAX_RECOVERIES = 3
    _OD_MASTER_WAIT_S = 30 * 60

    def _od_begin(self, url: str, resume: float) -> None:
        self._od_url = url
        self._od_last_pos = max(0.0, float(resume or 0))
        self._od_mpv_dur = 0.0
        self._od_recoveries = 0
        self._od_noted = 0.0

    def _od_note(self) -> None:
        """Where the file is (twice a second) and mpv's own length."""
        now = time.monotonic()
        if now - getattr(self, "_od_noted", 0.0) < 0.5:
            return
        self._od_noted = now
        try:
            p = self._mpv.mpv.time_pos
            d = self._mpv.mpv.duration
        except Exception:  # noqa: BLE001
            return
        if p and p > 0:
            self._od_last_pos = float(p)
        if d and d > 0:
            self._od_mpv_dur = float(d)

    def _od_ended_early(self, extras: Optional[dict]) -> bool:
        if not getattr(self, "_od_url", None):
            return False       # not started through play_and_wait
        try:
            d = float((extras or {}).get("duration_seconds") or 0)
        except (TypeError, ValueError):
            d = 0.0
        # mpv's length comes from the file itself (and survives the
        # drop); the library's can be off by a minute on some rips.
        d = getattr(self, "_od_mpv_dur", 0.0) or d
        return d > 0 and d - getattr(self, "_od_last_pos", 0.0) \
            > self._OD_CUT_SHORT_S

    def _master_up(self) -> bool:
        try:
            base = (StationManager().server_conf.get("master_url")
                    or "").rstrip("/")
        except Exception:  # noqa: BLE001
            base = ""
        if not base:
            return True        # the master is this box
        try:
            import requests
            return requests.get(base + "/system/health",
                                timeout=3).status_code < 500
        except Exception:  # noqa: BLE001
            return False

    def _od_tick(self) -> None:
        """_od_note, never raising (it runs inside the end-detection
        loop — an error there must not hide the real end)."""
        try:
            self._od_note()
        except Exception:  # noqa: BLE001
            pass

    def _od_dropped(self, extras: Optional[dict]) -> bool:
        """playback ended short of the file: a dropped stream. Any
        trouble working it out reads as "no" — never as "not ended"."""
        try:
            return self._od_ended_early(extras)
        except Exception:  # noqa: BLE001
            return False

    def _od_recover(self) -> str:
        """The stream dropped: wait for the master, then reload the file
        where it stopped. 'resumed', 'left' (a tune / Back / Stop / exit
        arrived), or 'gave_up' (too many drops, or no master for 30 min)."""
        if self._od_recoveries >= self._OD_MAX_RECOVERIES:
            return "gave_up"
        self._od_recoveries += 1
        at = max(0.0, self._od_last_pos - 5.0)
        _log.info("stream dropped at %.0fs — waiting for the master, then "
                  "resuming at %.0fs", self._od_last_pos, at)
        waited = 0.0
        next_probe = 0.0
        while not self._stop_event.is_set():
            if self._drain_api_queue() == "exit":
                self._stop_event.set()
                return "left"
            self._drain_channel_socket()
            if self._has_pending():
                return "left"
            if waited >= next_probe:
                if self._master_up():
                    break
                next_probe = waited + 5.0
            if waited >= self._OD_MASTER_WAIT_S:
                return "gave_up"
            time.sleep(0.25)
            waited += 0.25
        else:
            return "left"
        _log.info("master is back — resuming at %.0fs", at)
        self._mpv.send_command("loadfile", self._od_url, "replace",
                               f"start={at:.3f}")
        self._od_last_pos = at
        return "resumed"

    def _wait_for_change_or_eof(self, station: dict, started_at: float,
                                extras: Optional[dict] = None) -> None:
        """Like _wait_for_change(), but ALSO returns when mpv hits
        end-of-file — and on EOF injects a direct re-tune to the
        originating channel so a one-shot entry (a TV Shows episode)
        returns to its web page instead of sitting on a black frame.
        A short warm-up ignores the brief eof-reached=True blip mpv can
        report at load time before it starts decoding.

        While waiting it records watch-progress every ~10s and once more
        on exit (channel-change / Back / Stop / EOF) so resume +
        Continue Watching reflect on-TV viewing. `extras` carries the
        entry_uuid / user_id / db_path the recorder needs; it's None for
        PPV (which routes through _wait_for_change instead)."""
        last_record = 0.0
        while not self._stop_event.is_set():
            if self._drain_api_queue() == "exit":
                self._record_tvshow_progress(extras, final=True)
                self._stop_event.set()
                break
            self._drain_channel_socket()
            if self._has_pending():
                # A tune / Back / Stop is taking us away — save the spot.
                self._record_tvshow_progress(extras, final=True)
                return
            elapsed = time.monotonic() - started_at
            if elapsed > 2.5:
                try:
                    # playback_ended() = idle_active OR eof_reached. At EOF a
                    # single-entry playlist goes IDLE (eof_reached resets to
                    # False), so checking eof_reached alone misses the end and
                    # the episode hangs on its last frame. The 2.5s warm-up
                    # skips the brief idle window while the file is loading.
                    self._od_tick()
                    if self._mpv.playback_ended() and \
                            self._od_dropped(extras):
                        how = self._od_recover()
                        if how == "resumed":
                            started_at = time.monotonic()
                            last_record = 0.0
                            continue
                        # Left mid-wait, or gave up: save the spot (never
                        # "watched") and go back to the show.
                        self._record_tvshow_progress(extras, final=True)
                        if how == "gave_up":
                            ch = station.get("channel_number") \
                                if station else None
                            if ch is not None:
                                with self._pending_lock:
                                    self._pending = ("direct", int(ch))
                                    self._pending_rel = 0
                        return
                    if self._mpv.playback_ended():
                        # Episode finished — latch completion, then show the
                        # "Up Next" countdown card before rolling into the
                        # next episode (Netflix-style: a notice + a chance to
                        # cancel). The countdown returns:
                        #   "cancelled" — Back / a tune arrived → a pending is
                        #                 already set; just return and let it win.
                        #   "play"      — countdown elapsed or OK pressed → play
                        #                 the next episode.
                        #   "none"      — end of the show → return to the channel.
                        self._record_tvshow_progress(extras, final=True,
                                                      at_eof=True)
                        outcome = self._up_next_countdown(extras)
                        if outcome == "cancelled":
                            return  # Back / tune already pending — it wins
                        if outcome == "play":
                            if self._autoplay_next(extras) and \
                                    self._await_queued_play_file(6.0):
                                return  # next episode's play_file arrived
                        # "none", or autoplay failed → back to the channel.
                        ch = station.get("channel_number") if station else None
                        if ch is not None:
                            with self._pending_lock:
                                self._pending = ("direct", int(ch))
                                self._pending_rel = 0
                        return
                except Exception:  # noqa: BLE001
                    pass
                if elapsed - last_record >= 10.0:
                    last_record = elapsed
                    self._record_tvshow_progress(extras)
            time.sleep(0.05)

    def _wait_for_ppv_end(self, station: dict, started_at: float,
                          extras: Optional[dict]) -> None:
        """PPV: block until tune-away OR the movie ends, saving the spot
        ~every 10 s and once on the way out so a rental resumes where you
        left off (2026-10-10). At the end the spot is latched
        finished (no Resume offered next time) and the player returns to
        the PPV channel — same as the Mac player. No recording context
        (an older page) → it just waits / returns, as before."""
        last = 0.0
        while not self._stop_event.is_set():
            if self._drain_api_queue() == "exit":
                self._record_tvshow_progress(extras, final=True)
                self._stop_event.set()
                break
            self._drain_channel_socket()
            if self._has_pending():
                self._record_tvshow_progress(extras, final=True)
                return
            elapsed = time.monotonic() - started_at
            if elapsed > 2.5:
                self._od_tick()
                try:
                    ended = self._mpv.playback_ended()
                except Exception:  # noqa: BLE001
                    ended = False
                if ended and self._od_dropped(extras):
                    how = self._od_recover()
                    if how == "resumed":
                        started_at = time.monotonic()
                        last = 0.0
                        continue
                    self._record_tvshow_progress(extras, final=True)
                    if how == "gave_up":
                        ch = station.get("channel_number") if station else None
                        if ch is not None:
                            with self._pending_lock:
                                self._pending = ("direct", int(ch))
                                self._pending_rel = 0
                    return
                if ended:
                    self._record_tvshow_progress(extras, final=True,
                                                 at_eof=True)
                    ch = station.get("channel_number") if station else None
                    if ch is not None:
                        with self._pending_lock:
                            self._pending = ("direct", int(ch))
                            self._pending_rel = 0
                    return
                if elapsed - last >= 10.0:
                    last = elapsed
                    self._record_tvshow_progress(extras)
            time.sleep(0.03)

    def _server_port(self) -> int:
        """Local API server port (loopback). Matches the verified
        autoplay-next path's lookup."""
        # The key is server_port. This read "port", which no config
        # has, so a player on any port but 7979 called the wrong one.
        try:
            return listen_port.port(StationManager().server_conf)
        except Exception:  # noqa: BLE001
            return listen_port.port()

    def _hide_up_next_card(self, port: int) -> None:
        """Clear the Up Next card so it never lingers over the next
        episode or the hub. Best-effort."""
        try:
            import requests
            requests.post(f"http://127.0.0.1:{port}/library/up-next/hide",
                          headers={"User-Agent": _webview_ua()},
                          timeout=4)
        except Exception:  # noqa: BLE001
            pass

    def _up_next_countdown(self, extras: Optional[dict]) -> str:
        """Between an episode ending and the next one auto-playing, show
        the 'Up Next' countdown card and wait it out. Returns:
          "play"      — countdown elapsed, or OK pressed → play next.
          "cancelled" — Back / a tune arrived (user bailed). A pending is
                        already set (Back routes through Stop → channel
                        re-tune), so the caller just returns.
          "none"      — no next episode (end of show) → caller re-tunes
                        the originating channel.
        The card is rendered by the API server (overlay/state); this asks
        it to resolve the next episode + raise the card, then watches the
        same pending / queue signals the main wait loop does, so Back
        cancels for free and OK (up_next_now) skips the wait."""
        if not extras:
            return "none"
        uuid = extras.get("entry_uuid")
        if not uuid:
            return "none"
        port = self._server_port()
        seconds = 0
        try:
            import requests
            r = requests.post(
                f"http://127.0.0.1:{port}/library/entries/{uuid}/up-next-card",
                headers={"User-Agent": _webview_ua()}, timeout=8,
            )
            if r.status_code == 200:
                data = r.json() or {}
                if not data.get("has_next"):
                    return "none"
                seconds = int(data.get("seconds") or 0)
        except Exception as e:  # noqa: BLE001
            # If we can't raise the card, don't strand the user staring at
            # a frozen last frame — fall through to immediate autoplay.
            _log.debug("up-next-card request failed for %s: %s", uuid, e)
            return "play"
        if seconds <= 0:
            return "play"

        self._up_next_skip = False
        deadline = time.monotonic() + seconds
        outcome = "play"
        while time.monotonic() < deadline and not self._stop_event.is_set():
            if self._drain_api_queue() == "exit":
                self._stop_event.set()
                outcome = "cancelled"
                break
            self._drain_channel_socket()
            if self._has_pending():
                outcome = "cancelled"   # Back / channel-change wins
                break
            if self._up_next_skip:
                outcome = "play"        # OK pressed → play now
                break
            time.sleep(0.05)
        # Always pull the card down before we either play the next episode
        # or fall back to the channel.
        self._hide_up_next_card(port)
        return outcome

    def _autoplay_next(self, extras: Optional[dict]) -> bool:
        """On episode end, ask the local server to roll into the next
        episode (POST /library/entries/{uuid}/play-next). Returns True if
        the server queued one (it lands on the command queue, drained by
        _await_queued_play_file). False at the end of the show / on error,
        so the caller returns to the channel. UA marks us as the local
        webview so the household user resolves."""
        if not extras:
            return False
        uuid = extras.get("entry_uuid")
        if not uuid:
            return False
        try:
            import requests
            port = self._server_port()
            r = requests.post(
                f"http://127.0.0.1:{port}/library/entries/{uuid}/play-next",
                headers={"User-Agent": _webview_ua()}, timeout=8,
            )
            if r.status_code == 200:
                return bool((r.json() or {}).get("played"))
        except Exception as e:  # noqa: BLE001
            _log.debug("autoplay-next failed for %s: %s", uuid, e)
        return False

    def _await_queued_play_file(self, timeout: float) -> bool:
        """After autoplay-next queues the next episode, wait (briefly) for
        that play_file command to surface as a pending tune. Returns True
        when something pending arrives (the next episode — or a user tune/
        Back, which correctly wins). False on timeout → caller re-tunes the
        channel."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._stop_event.is_set():
            if self._drain_api_queue() == "exit":
                self._stop_event.set()
                return False
            self._drain_channel_socket()
            if self._has_pending():
                return True
            time.sleep(0.05)
        return False

    def _record_tvshow_progress(self, extras: Optional[dict],
                                final: bool = False,
                                at_eof: bool = False) -> None:
        """Write the current mpv playback position to the LOCAL
        watch_progress table (household user). Best-effort, off the
        HTTP path. No-op unless `extras` carries the recording context
        (entry_uuid / user_id / db_path) — TV Shows native playback and
        PPV rentals (2026-10-10). `final` is just for log clarity; `at_eof`
        snaps the position to the full duration so the completion
        threshold latches even if mpv reported time-pos slightly short."""
        if not extras:
            return
        uuid = extras.get("entry_uuid")
        user_id = extras.get("user_id")
        db_path = extras.get("db_path")
        if not uuid or not user_id or not db_path:
            return
        # mpv PROPERTIES (runtime state) are read via attribute access with
        # underscores — `mpv.time_pos`, NOT `mpv["time-pos"]` (subscript hits
        # the OPTIONS namespace → "property does not exist"). Same accessor
        # pattern as mpv_item.playback_ended(). Returns None when unavailable
        # (idle / between loadfiles), which we skip.
        try:
            pos = self._mpv.mpv.time_pos
        except Exception:  # noqa: BLE001
            pos = None
        try:
            mpv_dur = self._mpv.mpv.duration
        except Exception:  # noqa: BLE001
            mpv_dur = None
        try:
            cfg_dur = extras.get("duration_seconds")
            eff_dur = float(cfg_dur) if cfg_dur else (
                float(mpv_dur) if mpv_dur else None)
        except (TypeError, ValueError):
            eff_dur = None
        if at_eof and eff_dur and eff_dur > 0:
            pos = eff_dur
        if pos is None and not at_eof:
            # Left while the stream was down: mpv has no position.
            pos = getattr(self, "_od_last_pos", None) or None
        if pos is None:
            return
        try:
            pos = float(pos)
        except (TypeError, ValueError):
            return
        if pos < 0:
            return
        try:
            from krevon.server.api.watch_progress import record_progress
            record_progress(db_path, user_id, uuid, pos, eff_dur)
            _log.debug("watch-progress: wrote pos=%.1f ep=%s",
                       pos, (uuid or "")[:8])
        except Exception as e:  # noqa: BLE001
            _log.warning("watch-progress: record failed for %s: %s", uuid, e)

    # ---------------- helpers ----------------

    def _has_pending(self) -> bool:
        with self._pending_lock:
            # MUST also see accumulated up/down (_pending_rel): every
            # wait/settle loop polls this to wake on a channel change, and
            # up/down now set ONLY _pending_rel. Missing it here made
            # channel +/- a no-op (the loops never woke) — direct number
            # entry still worked because it sets _pending. (2026-06-15.)
            return self._pending is not None or self._pending_rel != 0

    def _interruptible_sleep(self, total_secs: float, tick: float = 0.03) -> bool:
        """Sleep for ``total_secs`` but bail early if a channel-change
        command arrives. Returns True if interrupted by a pending or
        stop event, False if the full duration elapsed.

        Used wherever the tuner needs to wait briefly without making
        rapid channel-flipping feel stuck. ``tick`` of 30ms gives
        ~33Hz responsiveness — well below human perceptible delay
        for a remote button press."""
        deadline = time.monotonic() + total_secs
        while time.monotonic() < deadline:
            if self._stop_event.is_set():
                return True
            if self._drain_api_queue() == "exit":
                self._stop_event.set()
                return True
            self._drain_channel_socket()
            if self._has_pending():
                return True
            time.sleep(min(tick, max(0.001, deadline - time.monotonic())))
        return False

    def _wait_for_change(self, timeout: Optional[float] = None) -> None:
        """Block until a channel-change pending arrives or stop set.
        Tighter polling than _interruptible_sleep — used when we have
        nothing to do but wait.

        ``timeout`` (seconds) makes the wait BOUNDED: return after that
        long even with no user input, so idle callers re-evaluate the
        schedule instead of parking forever. Before this, a master
        outage longer than the synced horizon left the box black/frozen
        permanently — even after the master came back and sync landed —
        until a family member happened to flip channels."""
        deadline = (time.monotonic() + timeout) if timeout else None
        while not self._stop_event.is_set():
            if self._drain_api_queue() == "exit":
                self._stop_event.set()
                break
            self._drain_channel_socket()
            if self._has_pending():
                return
            if deadline is not None and time.monotonic() >= deadline:
                return
            time.sleep(0.03)


_CORE_NAME_RE = re.compile(r"[A-Za-z0-9_]+_libretro")


def _libretro_core_file(name: str) -> Optional[str]:
    """This platform's file name for a libretro core name
    ("nestopia_libretro", or with any of .so / .dll / .dylib), or None when
    the name is anything else — a path, "..", an absolute path."""
    base = (name or "").strip()
    for ext in (".so", ".dll", ".dylib"):
        if base.endswith(ext):
            base = base[:-len(ext)]
            break
    if not _CORE_NAME_RE.fullmatch(base):
        return None
    return base + platform_compat.SHLIB_EXT


def _core_path_in(folder: str, fname: str) -> Optional[str]:
    """`folder`/`fname`, or None when that would land outside `folder`."""
    root = os.path.abspath(folder)
    p = os.path.abspath(os.path.join(root, fname))
    if os.path.dirname(p) != root:
        return None
    return p


def _coming_up_time(when: "datetime.datetime") -> str:
    """'8:00 PM' for the moment a gap ends, to the nearest minute (a gap
    that ends at 7:59:59.6 is the 8:00 show)."""
    from krevon.strftime_portable import strftime as _strftime
    rounded = (when + datetime.timedelta(seconds=30)).replace(second=0, microsecond=0)
    return _strftime(rounded, "%-I:%M %p")


def _squeeze_next_info(station: dict, next_path) -> dict:
    """What the squeezed-credits panel announces: the next programme in
    this block (next_path) or else the station's next block, plus the
    LATER list, from the player's synced library (krevon/squeeze_info.py
    — the master's Live TV promo asks the same questions). Best effort —
    {} on any failure."""
    try:
        from krevon.library_io import LibraryIO
        from krevon.db_util import connect_db
        conn = connect_db(LibraryIO().db_path)
    except Exception:  # noqa: BLE001
        return {}
    out: dict = {}
    try:
        from krevon import squeeze_info
        net = station.get("network_name")
        now = datetime.datetime.now()
        info = squeeze_info.next_info(conn, net, next_path, now)
        if info.get("off_air_next"):
            out["off_air_next"] = True
        if info.get("show_title"):
            from krevon.server.api.web_playback import _still_card_url
            out.update({
                "show_title": info["show_title"],
                "season_number": info.get("season_number", 0),
                "episode_number": info.get("episode_number", 0),
                "episode_title": info.get("episode_title", ""),
                "still_url": _still_card_url(info.get("still_path")),
            })
        st = info.get("starts_at")
        # The portable "%-I": Windows has no "%-" codes, and the error
        # (hidden at debug) left the panel without times there.
        from krevon.strftime_portable import strftime as _strftime
        out["starts_at"] = _strftime(st, "%-I:%M %p") if st else ""
        out["lineup"] = squeeze_info.lineup(conn, net, now,
                                            skip_first=not next_path)
    except Exception as e:  # noqa: BLE001
        _log.debug("squeeze next-info failed: %s", e)
    finally:
        conn.close()
    return out

