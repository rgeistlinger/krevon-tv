"""SDL2-fed input bridge for the embedded libretro core.

Phase 5 c4 of the Linux Qt player port. Companion to the Mac
``LibretroInput.swift`` (IOHIDManager + GameController.framework).
This module is the Linux/SDL2 equivalent so a libretro core running
in our Qt player actually responds to button presses.

Runtime model
-------------
* Daemon thread ("Krevon-SDL-Input") pumps SDL events at ~250 Hz.
* SDL is initialised with ``SDL_INIT_GAMECONTROLLER | SDL_INIT_JOYSTICK``.
  No video subsystem — controller hot-add comes from udev/evdev,
  no X server touch required.
* Each tick we (1) ``SDL_PumpEvents``, (2) scan ``SDL_NumJoysticks``
  for newly-attached game controllers, (3) read button + axis state
  for every open controller and snapshot it into ``_state[port][i]``.
* The libretro retro_input_state_t callback (which fires on the
  libretro run thread, NOT this pump thread) reads from that
  snapshot. Callback never touches SDL — keeps SDL access
  single-threaded while staying lock-free for the read path.

Why ctypes (not pysdl2)
-----------------------
Same pattern ``krevon/libretro_core.py`` uses for the libretro C ABI.
No new pip dep, just ``apt install libsdl2-2.0-0`` (already on the
test rig + bedroom). Ten-ish ctypes bindings is leaner than pulling
pysdl2 + pysdl2-dll into the requirements lockfile.

Default button mapping (v1 — no calibration UI yet)
---------------------------------------------------
SDL2's GameController API normalises pads by physical position
(SDL_BUTTON_A = south face, regardless of whether the print says
"A" or "B"). We map face-position-correct to libretro's SNES-style
layout, which RetroArch also does by default::

    SDL_A (south) -> JOYPAD_B   (Nintendo bottom face = "B")
    SDL_B (east)  -> JOYPAD_A   (Nintendo right  face = "A")
    SDL_X (west)  -> JOYPAD_Y   (Nintendo left   face = "Y")
    SDL_Y (north) -> JOYPAD_X   (Nintendo top    face = "X")

For NES games via Nestopia, the core internally treats JOYPAD_B as
NES-B and JOYPAD_A as NES-A — so on Mario, Xbox-east is jump,
Xbox-south is run. Matches RetroArch defaults.

Future
------
* Mirror the Mac `controllers.json` per-pad calibration for users
  who want a custom mapping (see ``project_controller_calibration.md``).
* Combo button reset (START+SELECT held 2s -> ``core.reset()``).
* Per-port preference / sticky port assignment when a known pad
  reconnects (currently first-come-first-served by free slot).
"""
from __future__ import annotations

import ctypes as C
import json
import logging
import os
import threading
import time
from typing import Callable, Dict, List, Optional

from krevon.qt import platform_compat
from krevon.libretro_core import (
    RETRO_DEVICE_JOYPAD,
    RETRO_DEVICE_ID_JOYPAD_A,
    RETRO_DEVICE_ID_JOYPAD_B,
    RETRO_DEVICE_ID_JOYPAD_X,
    RETRO_DEVICE_ID_JOYPAD_Y,
    RETRO_DEVICE_ID_JOYPAD_SELECT,
    RETRO_DEVICE_ID_JOYPAD_START,
    RETRO_DEVICE_ID_JOYPAD_UP,
    RETRO_DEVICE_ID_JOYPAD_DOWN,
    RETRO_DEVICE_ID_JOYPAD_LEFT,
    RETRO_DEVICE_ID_JOYPAD_RIGHT,
    RETRO_DEVICE_ID_JOYPAD_L,
    RETRO_DEVICE_ID_JOYPAD_R,
    RETRO_DEVICE_ID_JOYPAD_L2,
    RETRO_DEVICE_ID_JOYPAD_R2,
    RETRO_DEVICE_ID_JOYPAD_L3,
    RETRO_DEVICE_ID_JOYPAD_R3,
    JOYPAD_BUTTON_NAMES,
)

_log = logging.getLogger("Krevon.qt.libretro_input")


# ---------------------------------------------------------------------
# SDL2 constants (subset we use)
# ---------------------------------------------------------------------

SDL_INIT_JOYSTICK = 0x00000200
SDL_INIT_GAMECONTROLLER = 0x00002000

# SDL_GameControllerButton enum
SDL_CONTROLLER_BUTTON_A = 0
SDL_CONTROLLER_BUTTON_B = 1
SDL_CONTROLLER_BUTTON_X = 2
SDL_CONTROLLER_BUTTON_Y = 3
SDL_CONTROLLER_BUTTON_BACK = 4
SDL_CONTROLLER_BUTTON_GUIDE = 5
SDL_CONTROLLER_BUTTON_START = 6
SDL_CONTROLLER_BUTTON_LEFTSTICK = 7
SDL_CONTROLLER_BUTTON_RIGHTSTICK = 8
SDL_CONTROLLER_BUTTON_LEFTSHOULDER = 9
SDL_CONTROLLER_BUTTON_RIGHTSHOULDER = 10
SDL_CONTROLLER_BUTTON_DPAD_UP = 11
SDL_CONTROLLER_BUTTON_DPAD_DOWN = 12
SDL_CONTROLLER_BUTTON_DPAD_LEFT = 13
SDL_CONTROLLER_BUTTON_DPAD_RIGHT = 14

# SDL_GameControllerAxis enum
SDL_CONTROLLER_AXIS_LEFTX = 0
SDL_CONTROLLER_AXIS_LEFTY = 1
SDL_CONTROLLER_AXIS_RIGHTX = 2
SDL_CONTROLLER_AXIS_RIGHTY = 3
SDL_CONTROLLER_AXIS_TRIGGERLEFT = 4
SDL_CONTROLLER_AXIS_TRIGGERRIGHT = 5

# RetroPad button names — the wire-format used by the calibration
# wizard. Maps to RETRO_DEVICE_ID_JOYPAD_* on the libretro side.
RETROPAD_NAME_TO_ID = {
    "A":      RETRO_DEVICE_ID_JOYPAD_A,
    "B":      RETRO_DEVICE_ID_JOYPAD_B,
    "X":      RETRO_DEVICE_ID_JOYPAD_X,
    "Y":      RETRO_DEVICE_ID_JOYPAD_Y,
    "START":  RETRO_DEVICE_ID_JOYPAD_START,
    "SELECT": RETRO_DEVICE_ID_JOYPAD_SELECT,
    "L":      RETRO_DEVICE_ID_JOYPAD_L,
    "R":      RETRO_DEVICE_ID_JOYPAD_R,
    "L2":     RETRO_DEVICE_ID_JOYPAD_L2,
    "R2":     RETRO_DEVICE_ID_JOYPAD_R2,
    "L3":     RETRO_DEVICE_ID_JOYPAD_L3,
    "R3":     RETRO_DEVICE_ID_JOYPAD_R3,
    "UP":     RETRO_DEVICE_ID_JOYPAD_UP,
    "DOWN":   RETRO_DEVICE_ID_JOYPAD_DOWN,
    "LEFT":   RETRO_DEVICE_ID_JOYPAD_LEFT,
    "RIGHT":  RETRO_DEVICE_ID_JOYPAD_RIGHT,
}
RETROPAD_ID_TO_NAME = {v: k for k, v in RETROPAD_NAME_TO_ID.items()}

# On-disk profile store. Mirrors Mac's
# `~/Library/Application Support/KrevonPlayer/controllers.json`.
PROFILES_PATH = os.path.expanduser(
    "~/.local/share/krevon/libretro/controllers.json"
)

# Player publishes live input state here for the API process to
# read. Used to be: API process ran its own SDL instance — that
# turned out to silently fail on shared evdev devices (events get
# delivered to whichever SDL instance opened first), so we moved
# to a single-owner model: player owns SDL, API reads this file.
STATE_PATH = platform_compat.temp_path("krevon-input-state.json")

# Trigger threshold for treating analog L2/R2 as digital pressed.
# SDL int16 axis range is -32768..32767; triggers report 0..32767.
# 8192 ≈ 25% pressure.
TRIGGER_THRESHOLD = 8192

# Stick → dpad fallback deadzone. Helps Switch-style pads where the
# physical dpad sometimes isn't recognised as such.
STICK_DEADZONE = 16384  # ~50%

# SDL_HAT_* constants for SDL_JoystickGetHat return value.
SDL_HAT_CENTERED = 0x00
SDL_HAT_UP       = 0x01
SDL_HAT_RIGHT    = 0x02
SDL_HAT_DOWN     = 0x04
SDL_HAT_LEFT     = 0x08

_HAT_TO_DIRECTION = {
    SDL_HAT_UP:    "UP",
    SDL_HAT_RIGHT: "RIGHT",
    SDL_HAT_DOWN:  "DOWN",
    SDL_HAT_LEFT:  "LEFT",
}

# libretro supports ports 0..3. NES needs only port 0; SNES /
# multiplayer NES (Contra etc.) need 0+1; we provision 4 to be safe.
MAX_PORTS = 4


# Position-correct default mapping. Non-face-button mappings are
# 1:1 (start/select/shoulders/dpad/sticks).
DEFAULT_BUTTON_MAP: Dict[int, int] = {
    SDL_CONTROLLER_BUTTON_A:             RETRO_DEVICE_ID_JOYPAD_B,
    SDL_CONTROLLER_BUTTON_B:             RETRO_DEVICE_ID_JOYPAD_A,
    SDL_CONTROLLER_BUTTON_X:             RETRO_DEVICE_ID_JOYPAD_Y,
    SDL_CONTROLLER_BUTTON_Y:             RETRO_DEVICE_ID_JOYPAD_X,
    SDL_CONTROLLER_BUTTON_BACK:          RETRO_DEVICE_ID_JOYPAD_SELECT,
    SDL_CONTROLLER_BUTTON_START:         RETRO_DEVICE_ID_JOYPAD_START,
    SDL_CONTROLLER_BUTTON_LEFTSHOULDER:  RETRO_DEVICE_ID_JOYPAD_L,
    SDL_CONTROLLER_BUTTON_RIGHTSHOULDER: RETRO_DEVICE_ID_JOYPAD_R,
    SDL_CONTROLLER_BUTTON_LEFTSTICK:     RETRO_DEVICE_ID_JOYPAD_L3,
    SDL_CONTROLLER_BUTTON_RIGHTSTICK:    RETRO_DEVICE_ID_JOYPAD_R3,
    SDL_CONTROLLER_BUTTON_DPAD_UP:       RETRO_DEVICE_ID_JOYPAD_UP,
    SDL_CONTROLLER_BUTTON_DPAD_DOWN:     RETRO_DEVICE_ID_JOYPAD_DOWN,
    SDL_CONTROLLER_BUTTON_DPAD_LEFT:     RETRO_DEVICE_ID_JOYPAD_LEFT,
    SDL_CONTROLLER_BUTTON_DPAD_RIGHT:    RETRO_DEVICE_ID_JOYPAD_RIGHT,
}


# ---------------------------------------------------------------------
# SDL library loader
# ---------------------------------------------------------------------

def _profile_key(vid: int, pid: int) -> str:
    """Stable key for controllers.json. Linux SDL doesn't surface
    USB locationID through SDL_JoystickGetGUID in a stable way the
    same as macOS IOHID does, so we key on vid:pid only. That means
    two physically identical pads share a profile — fine for the
    common case (a household has one of each pad)."""
    return f"{vid:04x}:{pid:04x}"


def _load_sdl() -> C.CDLL:
    # Names are platform-specific (Linux .so / Windows SDL2.dll / macOS
    # .dylib); the Linux tuple is unchanged. See krevon/qt/platform_compat.
    from krevon.qt.platform_compat import sdl_lib_candidates

    candidates = sdl_lib_candidates()
    last_err = None
    for name in candidates:
        try:
            return C.CDLL(name)
        except OSError as e:
            last_err = e
            continue
    raise OSError(
        f"libSDL2 not found (tried {candidates}). On Linux: "
        f"apt install libsdl2-2.0-0; on Windows bundle SDL2.dll on %PATH%. "
        f"Last error: {last_err}"
    )


# ---------------------------------------------------------------------
# Input provider — singleton
# ---------------------------------------------------------------------


class LibretroInputProvider:
    """SDL2 → libretro joypad bridge. Singleton; use ``shared()``.

    Thread model::

        [pump thread]              [libretro run thread]
              │                            │
              ▼                            ▼
        SDL_PumpEvents             retro_input_state_t
        SDL_GC_GetButton                   │
        SDL_GC_GetAxis                     │
              │                            │
              └───── self._state[port][btn] ◀┘
                  (atomic int slots, no lock)

    SDL ctypes calls happen ONLY on the pump thread. The libretro
    callback reads from ``_state`` — no SDL touch from the run
    thread keeps SDL access single-threaded.
    """

    _instance: Optional["LibretroInputProvider"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def shared(cls) -> "LibretroInputProvider":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self) -> None:
        self._sdl: Optional[C.CDLL] = None
        self._initialized = False

        # Per-port snapshot. _state[port][button_id] = 0 or 1.
        # Pump thread replaces _state[port] atomically each tick;
        # readers only ever see a fully-coherent inner list.
        self._state: List[List[int]] = [[0] * 16 for _ in range(MAX_PORTS)]

        # Open SDL_GameController* per port (None = unused).
        # ctypes c_void_p; we keep the integer address.
        self._gc_per_port: List[Optional[int]] = [None] * MAX_PORTS
        # Underlying SDL_Joystick* per port (always co-opened so we
        # have raw button-index access for the calibration wizard).
        self._joy_per_port: List[Optional[int]] = [None] * MAX_PORTS

        # Cached metadata per port (vid, pid, loc, name) so the API
        # process can list controllers without re-querying SDL.
        self._meta_per_port: List[Optional[dict]] = [None] * MAX_PORTS

        # SDL_JoystickInstanceID -> port (so we don't re-open the same
        # physical pad on every scan tick).
        self._instance_to_port: Dict[int, int] = {}

        # Per-port last-press capture for the wizard. Tracks the most
        # recent rising-edge raw joystick button index + when.
        # Shape: {port: {"button": int, "time": float}} (1-indexed port).
        self._last_press: Dict[int, dict] = {}
        # Per-port wizard-active flag. While active, snapshot writes
        # to self._state are suppressed so wizard presses don't bleed
        # into the running game.
        self._capture_active: List[bool] = [False] * MAX_PORTS

        # On-disk profiles loaded from controllers.json.
        # Shape: {profile_key: {"vendorID": int, "productID": int,
        #         "locationID": int, "productName": str,
        #         "mapping": {NAME: button_index}, "preferredPort": int|None}}
        self._profiles: Dict[str, dict] = {}
        self._profiles_mtime: float = 0.0

        self._lock = threading.Lock()  # protects start/stop + slot writes
        self._stop_event = threading.Event()
        self._pump_thread: Optional[threading.Thread] = None
        # Tick counter — drives the 10Hz controllers.json mtime check
        # so the player picks up wizard saves without an explicit notify.
        self._tick_count = 0
        # Press listeners — fire on every rising edge (0→1) of any
        # logical RetroPad button, with (port_1based, action_name).
        # Used to bridge controller input into web channel pages
        # (channel 900 games browse) via krevonHandleControllerInput.
        self._press_callbacks: List[Callable[[int, str], None]] = []
        # Reset combo handler — fires (port_1based) when START+SELECT
        # are held simultaneously for ~2s. Tuner sets/clears this on
        # emulator tune-in/tune-out so the closure can call
        # core.reset() safely without leaking a reference to a
        # terminated core.
        self._reset_handler: Optional[Callable[[int], None]] = None
        # Per-port hold counter for the reset combo. Reset to 0 when
        # the combo is broken; bumps once per pump tick (4ms) when
        # both START + SELECT are held.
        self._reset_combo_held: List[int] = [0] * MAX_PORTS
        # Multiprocessing.Queue receiving calibration commands from
        # the API process. None when standalone / API process not
        # spawned. See _drain_command_queue for the protocol.
        self._cmd_queue = None
        # Bumped whenever any visible-to-API state changes; pump uses
        # this to decide if it needs to rewrite STATE_PATH.
        self._state_version = 0
        self._published_version = -1

    # ----------------------------------------------------------------
    # Public surface
    # ----------------------------------------------------------------

    def start(self) -> bool:
        """Initialise SDL + spawn the pump thread. Idempotent.

        Returns False if SDL2 isn't available; the libretro core will
        run but with no input (game sits on title screen).
        """
        with self._lock:
            if self._pump_thread is not None and self._pump_thread.is_alive():
                return True

            try:
                self._sdl = _load_sdl()
            except OSError as e:
                _log.warning("SDL2 unavailable — emulator input disabled: %s", e)
                self._sdl = None
                return False

            self._bind_sdl()

            # Windows: SDL needs a Win32 message pump for gamepad device +
            # input events; the headless player thread has none, so the pad
            # enumerates stale and every button read returns 0. Force the
            # XInput backend (RAWINPUT=0) — it POLLS the controller slots
            # directly, needing no message pump for detection OR input — plus
            # give SDL its own joystick thread. (Belt-and-suspenders: these
            # are also exported as env in krevon_player_qt main(), which is
            # what actually takes effect since hints are read at init.) MUST
            # be before SDL_Init. Windows-only; Linux input path unchanged.
            if platform_compat.IS_WINDOWS:
                self._sdl.SDL_SetHint(b"SDL_JOYSTICK_THREAD", b"1")
                self._sdl.SDL_SetHint(b"SDL_JOYSTICK_RAWINPUT", b"0")
                _log.info("Windows: forcing SDL XInput backend "
                          "(RAWINPUT=0) + dedicated joystick thread")

            rc = self._sdl.SDL_Init(
                SDL_INIT_GAMECONTROLLER | SDL_INIT_JOYSTICK
            )
            if rc != 0:
                err = self._sdl.SDL_GetError()
                _log.warning(
                    "SDL_Init failed (rc=%d): %s",
                    rc,
                    err.decode("utf-8", "replace") if err else "(no error msg)",
                )
                self._sdl = None
                return False
            self._initialized = True
            self._maybe_load_mapping_db()
            self._reload_profiles_if_changed()

            self._stop_event.clear()
            self._pump_thread = threading.Thread(
                target=self._pump_loop,
                name="Krevon-SDL-Input",
                daemon=True,
            )
            self._pump_thread.start()
            _log.info(
                "LibretroInputProvider started (SDL2 %s)",
                self._sdl_version_string() or "?",
            )
            return True

    def stop(self) -> None:
        """Shut down pump + SDL. Safe even if start() never succeeded."""
        self._stop_event.set()
        t = self._pump_thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        self._pump_thread = None

        with self._lock:
            if self._sdl is not None:
                for port, gc in enumerate(self._gc_per_port):
                    if gc:
                        try:
                            self._sdl.SDL_GameControllerClose(gc)
                        except Exception:
                            pass
                self._gc_per_port = [None] * MAX_PORTS
                self._instance_to_port.clear()
                if self._initialized:
                    try:
                        self._sdl.SDL_Quit()
                    except Exception:
                        pass
                    self._initialized = False

    def input_state(self, port: int, device: int, index: int,
                    button_id: int) -> int:
        """libretro retro_input_state_t callback.

        Called on the libretro run thread at retro_run rate (~60 Hz).
        Lock-free read of the snapshot the pump thread maintains.
        """
        if device != RETRO_DEVICE_JOYPAD:
            return 0
        if port < 0 or port >= MAX_PORTS:
            return 0
        if button_id < 0 or button_id >= 16:
            return 0
        # Two atomic list-index ops under the GIL; even if the pump
        # thread replaces self._state[port] mid-call we still get a
        # valid 0/1 from one consistent inner list.
        return self._state[port][button_id]

    def attached_ports(self) -> List[int]:
        """Helper for status / future calibration UI."""
        return [p for p, gc in enumerate(self._gc_per_port) if gc is not None]

    def set_command_queue(self, queue) -> None:
        """Attach a multiprocessing.Queue used by the API process to
        forward calibration commands. Called from krevon_player_qt.py
        before start(); idempotent if the queue is already set."""
        self._cmd_queue = queue

    def set_reset_handler(
        self, fn: Optional[Callable[[int], None]]
    ) -> None:
        """Install (or clear with None) the reset-combo handler.
        Tuner sets this when an emulator session starts and clears
        on tune-away so the closure can hold a fresh core reference
        without outliving it.
        """
        self._reset_handler = fn
        # Clear in-progress hold counters so a session-boundary
        # press doesn't fire stale.
        self._reset_combo_held = [0] * MAX_PORTS

    def add_press_callback(
        self, fn: Callable[[int, str], None]
    ) -> None:
        """Register a listener that fires (port_1based, action_name)
        on every rising-edge press of a logical RetroPad button.

        Used to bridge controller input into web channels (e.g.
        games_tv_browse.html's window.krevonHandleControllerInput).
        Multiple callbacks supported; each runs in the input pump
        thread, so cross-thread Qt work must be marshalled via
        signal/slot at the callback site.
        """
        self._press_callbacks.append(fn)

    # ----------------------------------------------------------------
    # Calibration / profile API — mirrors LibretroInput.swift on Mac.
    # All methods accept 1-INDEXED port numbers to match the wire
    # format the wizard uses (port=1 = first controller).
    # ----------------------------------------------------------------

    def list_controllers(self) -> List[dict]:
        """Snapshot of currently attached controllers — feeds
        GET /player/emulator/controllers."""
        out = []
        for port_zero in range(MAX_PORTS):
            meta = self._meta_per_port[port_zero]
            if meta is None:
                continue
            profile = self._profiles.get(meta["profileKey"])
            mapping = (profile.get("mapping") if profile else None) or {}
            has_custom = bool(mapping)
            out.append({
                "port": port_zero + 1,           # 1-indexed for wire
                "vendorID": meta["vendorID"],
                "productID": meta["productID"],
                "locationID": meta["locationID"],
                "productName": meta["productName"],
                "profileKey": meta["profileKey"],
                "hasCustomProfile": has_custom,
                "mapping": mapping,
                "numButtons": meta["numButtons"],
            })
        return out

    def set_calibration(self, port: int, active: bool) -> bool:
        """Enter/leave wizard mode for a port. While active, snapshot
        writes for that port AND bridge press dispatch are suppressed
        so the user's calibration presses don't bleed into the running
        game OR fire as nav actions in the games browse page."""
        idx = port - 1
        if idx < 0 or idx >= MAX_PORTS:
            return False
        self._capture_active[idx] = active
        if active:
            # Clear any prior capture so the next press is fresh.
            self._last_press.pop(port, None)
            # Also zero this port's snapshot so a held button doesn't
            # fire a stale rising edge into the game when calibration
            # ends.
            self._state[idx] = [0] * 16
        self._bump_version()
        return True

    def last_capture(self, port: int) -> Optional[dict]:
        """Most recent rising-edge press on this port. Returns
        {usage: int, ageMs: int} or None if no press captured yet.
        ('usage' is the SDL joystick button INDEX on Linux — name
        kept for wire-format compatibility with the Mac wizard.)"""
        cap = self._last_press.get(port)
        if not cap:
            return None
        age_ms = max(0, int((time.time() - cap["time"]) * 1000))
        return {"usage": cap["button"], "ageMs": age_ms}

    def consume_capture(self, port: int) -> bool:
        """Wizard calls this after accepting a press so the next poll
        waits for the next button."""
        if port in self._last_press:
            self._last_press.pop(port, None)
            self._bump_version()
        return True

    def save_mapping(self, port: int,
                     mapping: Dict[str, int]) -> bool:
        """Persist a wizard-produced mapping for the controller at
        `port`. mapping is {RetroPad name -> SDL joystick button idx}.
        Effective immediately on next pump tick + persisted to
        controllers.json so it survives restart."""
        idx = port - 1
        if idx < 0 or idx >= MAX_PORTS:
            return False
        meta = self._meta_per_port[idx]
        if meta is None:
            return False
        key = meta["profileKey"]
        existing = self._profiles.get(key, {})
        profile = {
            "vendorID": meta["vendorID"],
            "productID": meta["productID"],
            "locationID": meta["locationID"],
            "productName": meta["productName"],
            "mapping": dict(mapping),
            "preferredPort": existing.get("preferredPort"),
        }
        self._profiles[key] = profile
        ok = self._save_profiles()
        if ok:
            # Defensive: a successful save_mapping is the wizard's
            # logical "done" — clear capture_active so the page's
            # post-wizard "press A to continue" reaches the bridge
            # even if the page didn't explicitly POST /calibrate
            # {active:false} as part of its cleanup. (games_tv_browse
            # .html's finishWizard had this bug 2026-04-27 — wedged
            # the whole interface until manually cleared.)
            self._capture_active[idx] = False
            self._bump_version()
        return ok

    def delete_mapping(self, port: int) -> bool:
        """Wipe the saved profile for the controller at `port`.
        Reverts to SDL_GameController defaults next pump tick."""
        idx = port - 1
        if idx < 0 or idx >= MAX_PORTS:
            return False
        meta = self._meta_per_port[idx]
        if meta is None:
            return False
        self._profiles.pop(meta["profileKey"], None)
        ok = self._save_profiles()
        if ok:
            self._bump_version()
        return ok

    def set_preferred_port(self, current_port: int,
                           desired_port: int) -> bool:
        """Persist a preferred port for the controller at
        `current_port`. Effective on next replug or restart — we
        don't shuffle attached controllers mid-session."""
        idx = current_port - 1
        if idx < 0 or idx >= MAX_PORTS:
            return False
        if desired_port < 1 or desired_port > MAX_PORTS:
            return False
        meta = self._meta_per_port[idx]
        if meta is None:
            return False
        key = meta["profileKey"]
        profile = self._profiles.setdefault(key, {
            "vendorID": meta["vendorID"],
            "productID": meta["productID"],
            "locationID": meta["locationID"],
            "productName": meta["productName"],
            "mapping": {},
            "preferredPort": None,
        })
        profile["preferredPort"] = desired_port
        return self._save_profiles()

    # ----------------------------------------------------------------
    # Profile persistence (controllers.json)
    # ----------------------------------------------------------------

    def _reload_profiles_if_changed(self) -> bool:
        """Re-read controllers.json if its mtime has advanced since
        the last load. Cheap to call from the pump tick — stat is one
        syscall and the file is tiny."""
        try:
            st = os.stat(PROFILES_PATH)
        except FileNotFoundError:
            if self._profiles_mtime != 0.0:
                self._profiles = {}
                self._profiles_mtime = 0.0
            return False
        except OSError:
            return False
        if st.st_mtime <= self._profiles_mtime:
            return False
        try:
            with open(PROFILES_PATH, "r", encoding="utf-8") as fp:
                data = json.load(fp)
        except (OSError, json.JSONDecodeError) as e:
            _log.warning("controllers.json load failed: %s", e)
            return False
        if not isinstance(data, dict):
            _log.warning("controllers.json is not an object — ignoring")
            return False
        self._profiles = data
        self._profiles_mtime = st.st_mtime
        _log.info(
            "controllers.json loaded — %d profile(s)", len(self._profiles)
        )
        return True

    def _save_profiles(self) -> bool:
        try:
            os.makedirs(os.path.dirname(PROFILES_PATH), exist_ok=True)
            tmp = PROFILES_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fp:
                json.dump(self._profiles, fp, indent=2, sort_keys=True)
            os.replace(tmp, PROFILES_PATH)
            # Bump our own cached mtime so the next pump tick doesn't
            # re-read the file we just wrote.
            try:
                self._profiles_mtime = os.stat(PROFILES_PATH).st_mtime
            except OSError:
                pass
            return True
        except OSError as e:
            _log.warning("controllers.json save failed: %s", e)
            return False

    # ----------------------------------------------------------------
    # SDL ctypes bindings
    # ----------------------------------------------------------------

    def _bind_sdl(self) -> None:
        s = self._sdl
        s.SDL_Init.argtypes = [C.c_uint32]
        s.SDL_Init.restype = C.c_int
        s.SDL_SetHint.argtypes = [C.c_char_p, C.c_char_p]
        s.SDL_SetHint.restype = C.c_int
        s.SDL_Quit.argtypes = []
        s.SDL_Quit.restype = None
        s.SDL_GetError.argtypes = []
        s.SDL_GetError.restype = C.c_char_p
        s.SDL_PumpEvents.argtypes = []
        s.SDL_PumpEvents.restype = None
        s.SDL_NumJoysticks.argtypes = []
        s.SDL_NumJoysticks.restype = C.c_int
        s.SDL_IsGameController.argtypes = [C.c_int]
        s.SDL_IsGameController.restype = C.c_int  # SDL_bool ≡ int
        s.SDL_GameControllerOpen.argtypes = [C.c_int]
        s.SDL_GameControllerOpen.restype = C.c_void_p
        s.SDL_GameControllerClose.argtypes = [C.c_void_p]
        s.SDL_GameControllerClose.restype = None
        s.SDL_GameControllerGetAttached.argtypes = [C.c_void_p]
        s.SDL_GameControllerGetAttached.restype = C.c_int
        s.SDL_GameControllerName.argtypes = [C.c_void_p]
        s.SDL_GameControllerName.restype = C.c_char_p
        s.SDL_GameControllerNameForIndex.argtypes = [C.c_int]
        s.SDL_GameControllerNameForIndex.restype = C.c_char_p
        s.SDL_GameControllerGetButton.argtypes = [C.c_void_p, C.c_int]
        s.SDL_GameControllerGetButton.restype = C.c_uint8
        s.SDL_GameControllerGetAxis.argtypes = [C.c_void_p, C.c_int]
        s.SDL_GameControllerGetAxis.restype = C.c_int16
        s.SDL_GameControllerGetJoystick.argtypes = [C.c_void_p]
        s.SDL_GameControllerGetJoystick.restype = C.c_void_p
        s.SDL_JoystickInstanceID.argtypes = [C.c_void_p]
        s.SDL_JoystickInstanceID.restype = C.c_int32
        s.SDL_GetVersion.argtypes = [C.c_void_p]
        s.SDL_GetVersion.restype = None
        # Joystick API — required for raw button index access during
        # the calibration wizard (GameController API normalises and
        # may rename or drop physical buttons it can't map).
        s.SDL_JoystickNumButtons.argtypes = [C.c_void_p]
        s.SDL_JoystickNumButtons.restype = C.c_int
        s.SDL_JoystickGetButton.argtypes = [C.c_void_p, C.c_int]
        s.SDL_JoystickGetButton.restype = C.c_uint8
        s.SDL_JoystickGetAxis.argtypes = [C.c_void_p, C.c_int]
        s.SDL_JoystickGetAxis.restype = C.c_int16
        s.SDL_JoystickGetVendor.argtypes = [C.c_void_p]
        s.SDL_JoystickGetVendor.restype = C.c_uint16
        s.SDL_JoystickGetProduct.argtypes = [C.c_void_p]
        s.SDL_JoystickGetProduct.restype = C.c_uint16
        s.SDL_JoystickName.argtypes = [C.c_void_p]
        s.SDL_JoystickName.restype = C.c_char_p
        # HAT switch (d-pad) and axis count — needed for the wizard's
        # d-pad steps which capture via direction, not button index.
        s.SDL_JoystickNumHats.argtypes = [C.c_void_p]
        s.SDL_JoystickNumHats.restype = C.c_int
        s.SDL_JoystickGetHat.argtypes = [C.c_void_p, C.c_int]
        s.SDL_JoystickGetHat.restype = C.c_uint8
        s.SDL_JoystickNumAxes.argtypes = [C.c_void_p]
        s.SDL_JoystickNumAxes.restype = C.c_int
        # Optional — used to load extra mappings if a
        # gamecontrollerdb.txt is present. ``SDL_GameControllerAdd
        # MappingsFromFile`` is a header-only macro (expands to
        # SDL_RWFromFile + SDL_GameControllerAddMappingsFromRW), not
        # an exported symbol — so bind the underlying primitives.
        # If either is missing we just skip db loading; SDL's
        # built-in mapping table covers nearly every popular pad.
        self._can_load_mapping_db = False
        try:
            s.SDL_RWFromFile.argtypes = [C.c_char_p, C.c_char_p]
            s.SDL_RWFromFile.restype = C.c_void_p
            s.SDL_GameControllerAddMappingsFromRW.argtypes = [
                C.c_void_p, C.c_int,
            ]
            s.SDL_GameControllerAddMappingsFromRW.restype = C.c_int
            self._can_load_mapping_db = True
        except AttributeError as e:
            _log.info("mapping-db loader unavailable on this SDL2: %s", e)

    def _sdl_version_string(self) -> Optional[str]:
        if self._sdl is None:
            return None
        try:
            ver = (C.c_uint8 * 3)()
            self._sdl.SDL_GetVersion(C.byref(ver))
            return f"{ver[0]}.{ver[1]}.{ver[2]}"
        except Exception:
            return None

    def _maybe_load_mapping_db(self) -> None:
        """Look in common locations for ``gamecontrollerdb.txt``.

        SDL2 has built-in mappings for most popular pads; this is a
        fallback for less-common controllers and for users who want
        to bundle their own mapping table.
        """
        if not getattr(self, "_can_load_mapping_db", False):
            _log.info(
                "mapping-db loader unavailable; using SDL built-ins only"
            )
            return
        candidates = (
            os.path.expanduser(
                "~/.local/share/krevon/libretro/gamecontrollerdb.txt"
            ),
            "/usr/share/games/SDL2-mappings/gamecontrollerdb.txt",
            "/usr/share/SDL2/gamecontrollerdb.txt",
            os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "..", "..", "runtime", "gamecontrollerdb.txt",
            ),
        )
        for path in candidates:
            if not os.path.isfile(path):
                continue
            try:
                rw = self._sdl.SDL_RWFromFile(path.encode("utf-8"), b"rb")
                if not rw:
                    _log.warning("SDL_RWFromFile(%s) returned NULL", path)
                    return
                # `freerw=1` tells SDL to close the RWops once it's
                # done parsing — no leak.
                added = self._sdl.SDL_GameControllerAddMappingsFromRW(rw, 1)
            except Exception as e:
                _log.warning("mapping db load from %s raised: %s", path, e)
                return
            if added > 0:
                _log.info("loaded %d pad mappings from %s", added, path)
            else:
                _log.warning(
                    "loaded 0 mappings from %s — SDL parse error?", path
                )
            return
        _log.info(
            "no gamecontrollerdb.txt in known locations; using SDL built-ins"
        )

    # ----------------------------------------------------------------
    # Pump thread
    # ----------------------------------------------------------------

    def _pump_loop(self) -> None:
        period = 1.0 / 250.0
        next_tick = time.monotonic()
        while not self._stop_event.is_set():
            try:
                self._drain_command_queue()
                self._sdl.SDL_PumpEvents()
                self._scan_for_new_controllers()
                self._poll_state()
                self._maybe_publish_state()
            except Exception as e:
                _log.exception("input pump tick raised: %s", e)
            next_tick += period
            slack = next_tick - time.monotonic()
            if slack > 0:
                time.sleep(slack)
            elif slack < -0.5:
                next_tick = time.monotonic()
        _log.info("LibretroInputProvider pump exited")

    # ----------------------------------------------------------------
    # API-process bridge — command queue draining + state publishing
    # ----------------------------------------------------------------

    def _bump_version(self) -> None:
        """Mark visible-to-API state as changed so the next pump tick
        rewrites STATE_PATH."""
        self._state_version += 1

    def _drain_command_queue(self) -> None:
        """Process at most a handful of queued commands per tick so
        we don't starve the actual input poll under load."""
        q = self._cmd_queue
        if q is None:
            return
        for _ in range(8):
            try:
                cmd = q.get_nowait()
            except Exception:
                return
            try:
                op = cmd.get("op")
                if op == "set_calibration":
                    self.set_calibration(int(cmd["port"]),
                                         bool(cmd.get("active", False)))
                elif op == "consume_capture":
                    self.consume_capture(int(cmd["port"]))
                elif op == "save_mapping":
                    self.save_mapping(int(cmd["port"]),
                                      dict(cmd.get("mapping") or {}))
                elif op == "delete_mapping":
                    self.delete_mapping(int(cmd["port"]))
                elif op == "set_preferred_port":
                    self.set_preferred_port(
                        int(cmd["current_port"]),
                        int(cmd["desired_port"]),
                    )
                else:
                    _log.warning("unknown input cmd op: %r", op)
            except Exception as e:
                _log.warning(
                    "input cmd %r dispatch raised: %s", cmd, e
                )

    def _maybe_publish_state(self) -> None:
        """Atomically write STATE_PATH if anything API-visible has
        changed since the last publish. Cheap when nothing changed
        (just an int compare)."""
        if self._state_version == self._published_version:
            return
        try:
            payload = {
                "controllers": self.list_controllers(),
                "last_press": {
                    str(p): {
                        "usage": cap.get("button"),
                        "direction": cap.get("direction"),
                        "captured_at": cap["time"],
                    }
                    for p, cap in self._last_press.items()
                },
            }
            tmp = STATE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fp:
                json.dump(payload, fp)
            os.replace(tmp, STATE_PATH)
            self._published_version = self._state_version
        except OSError as e:
            _log.warning("publish %s failed: %s", STATE_PATH, e)

    def _scan_for_new_controllers(self) -> None:
        n = self._sdl.SDL_NumJoysticks()
        for i in range(n):
            if not self._sdl.SDL_IsGameController(i):
                continue
            gc = self._sdl.SDL_GameControllerOpen(i)
            if not gc:
                continue
            joystick = self._sdl.SDL_GameControllerGetJoystick(gc)
            if not joystick:
                # Open succeeded but joystick handle invalid — defensive.
                continue
            instance_id = int(self._sdl.SDL_JoystickInstanceID(joystick))
            if instance_id in self._instance_to_port:
                # Already owned by a port; SDL_GameControllerOpen on an
                # already-open device is reference-counted but we don't
                # close — let the existing slot keep ownership.
                continue
            free_port = next(
                (p for p in range(MAX_PORTS) if self._gc_per_port[p] is None),
                None,
            )
            if free_port is None:
                # All slots used. Drop our extra ref.
                self._sdl.SDL_GameControllerClose(gc)
                continue
            self._gc_per_port[free_port] = gc
            self._joy_per_port[free_port] = joystick
            self._instance_to_port[instance_id] = free_port
            # Capture metadata once so the API process / wizard can
            # describe the controller without re-querying SDL.
            try:
                vid = int(self._sdl.SDL_JoystickGetVendor(joystick))
                pid = int(self._sdl.SDL_JoystickGetProduct(joystick))
                jname_b = self._sdl.SDL_JoystickName(joystick)
                jname = (jname_b.decode("utf-8", "replace")
                         if jname_b else "(unknown)")
                num_buttons = int(self._sdl.SDL_JoystickNumButtons(joystick))
            except Exception as e:
                _log.warning("joystick meta query raised: %s", e)
                vid, pid, jname, num_buttons = 0, 0, "(unknown)", 0
            self._meta_per_port[free_port] = {
                "vendorID": vid,
                "productID": pid,
                "locationID": instance_id,  # SDL doesn't expose USB
                                            # location on Linux; use
                                            # instance_id as a stable
                                            # token for this session.
                "productName": jname,
                "instanceID": instance_id,
                "numButtons": num_buttons,
                "profileKey": _profile_key(vid, pid),
            }
            name_b = self._sdl.SDL_GameControllerNameForIndex(i)
            name = (
                name_b.decode("utf-8", "replace") if name_b else jname
            )
            _log.info(
                "controller attached on port %d: %s "
                "(vid=0x%04x pid=0x%04x instance=%d buttons=%d)",
                free_port, name, vid, pid, instance_id, num_buttons,
            )
            self._bump_version()

    def _poll_state(self) -> None:
        self._tick_count += 1
        # Cheap mtime check — picks up wizard saves from the API
        # process without an explicit notify.
        if self._tick_count % 25 == 0:  # ~10Hz, plenty for wizard latency
            self._reload_profiles_if_changed()

        for port in range(MAX_PORTS):
            gc = self._gc_per_port[port]
            if not gc:
                continue
            if not self._sdl.SDL_GameControllerGetAttached(gc):
                _log.info("controller on port %d detached", port)
                try:
                    self._sdl.SDL_GameControllerClose(gc)
                except Exception:
                    pass
                self._gc_per_port[port] = None
                self._joy_per_port[port] = None
                self._meta_per_port[port] = None
                stale = [
                    k for k, v in self._instance_to_port.items() if v == port
                ]
                for k in stale:
                    del self._instance_to_port[k]
                self._state[port] = [0] * 16
                self._last_press.pop(port + 1, None)
                self._bump_version()
                continue

            joystick = self._joy_per_port[port]
            meta = self._meta_per_port[port]
            profile = (
                self._profiles.get(meta["profileKey"]) if meta else None
            )
            custom_map = (profile.get("mapping") if profile else None) or {}

            new_state = [0] * 16
            if custom_map and joystick:
                # User has calibrated this pad — use raw SDL_Joystick
                # button indices from the profile.
                for retro_name, btn_idx in custom_map.items():
                    retro_id = RETROPAD_NAME_TO_ID.get(retro_name)
                    if retro_id is None:
                        continue
                    try:
                        if self._sdl.SDL_JoystickGetButton(joystick,
                                                          int(btn_idx)):
                            new_state[retro_id] = 1
                    except Exception:
                        pass
            else:
                # No custom profile — fall back to SDL_GameController's
                # default mapping (works for pads in SDL's built-in DB).
                for sdl_btn, retro_btn in DEFAULT_BUTTON_MAP.items():
                    if self._sdl.SDL_GameControllerGetButton(gc, sdl_btn):
                        new_state[retro_btn] = 1

            # Analog triggers as L2/R2 (always, regardless of profile —
            # wizard doesn't currently calibrate axes).
            tl = self._sdl.SDL_GameControllerGetAxis(
                gc, SDL_CONTROLLER_AXIS_TRIGGERLEFT
            )
            tr = self._sdl.SDL_GameControllerGetAxis(
                gc, SDL_CONTROLLER_AXIS_TRIGGERRIGHT
            )
            if tl > TRIGGER_THRESHOLD and not custom_map:
                new_state[RETRO_DEVICE_ID_JOYPAD_L2] = 1
            if tr > TRIGGER_THRESHOLD and not custom_map:
                new_state[RETRO_DEVICE_ID_JOYPAD_R2] = 1

            # Physical d-pad hat → directions. Read straight from the
            # joystick hat for BOTH calibrated and uncalibrated pads.
            # Critical for calibrated pads: the wizard only saves button
            # INDICES, and a hat-style d-pad (e.g. 8Bitdo SN30 Pro in
            # D-input mode, where the d-pad is HAT0) has no button index,
            # so it's silently absent from the custom profile. Without
            # this block the custom-profile branch above reads only the
            # face buttons and the d-pad is dead in-game while the left
            # stick still works (2026-06-13 office incident). Bitmask
            # test because SDL hats report diagonals (UP|RIGHT, etc.).
            if joystick:
                try:
                    num_hats = int(self._sdl.SDL_JoystickNumHats(joystick))
                except Exception:
                    num_hats = 0
                for hat_idx in range(num_hats):
                    try:
                        hv = int(self._sdl.SDL_JoystickGetHat(joystick, hat_idx))
                    except Exception:
                        continue
                    if hv & SDL_HAT_UP:
                        new_state[RETRO_DEVICE_ID_JOYPAD_UP] = 1
                    if hv & SDL_HAT_DOWN:
                        new_state[RETRO_DEVICE_ID_JOYPAD_DOWN] = 1
                    if hv & SDL_HAT_LEFT:
                        new_state[RETRO_DEVICE_ID_JOYPAD_LEFT] = 1
                    if hv & SDL_HAT_RIGHT:
                        new_state[RETRO_DEVICE_ID_JOYPAD_RIGHT] = 1

            # Left stick → dpad fallback. Active for both calibrated +
            # uncalibrated pads — d-pad isn't part of the wizard yet.
            lx = self._sdl.SDL_GameControllerGetAxis(
                gc, SDL_CONTROLLER_AXIS_LEFTX
            )
            ly = self._sdl.SDL_GameControllerGetAxis(
                gc, SDL_CONTROLLER_AXIS_LEFTY
            )
            if lx < -STICK_DEADZONE:
                new_state[RETRO_DEVICE_ID_JOYPAD_LEFT] = 1
            elif lx > STICK_DEADZONE:
                new_state[RETRO_DEVICE_ID_JOYPAD_RIGHT] = 1
            if ly < -STICK_DEADZONE:
                new_state[RETRO_DEVICE_ID_JOYPAD_UP] = 1
            elif ly > STICK_DEADZONE:
                new_state[RETRO_DEVICE_ID_JOYPAD_DOWN] = 1

            # Wizard capture — rising edge on any RAW joystick button.
            # Always done, regardless of profile state, so the wizard
            # works on uncalibrated pads.
            if joystick and meta and self._capture_active[port]:
                self._capture_wizard_press(port, joystick,
                                           meta["numButtons"])

            # Rising-edge dispatch to web bridge. Skipped during
            # wizard so calibration presses don't leak through to
            # the games browse page.
            if (self._press_callbacks and not self._capture_active[port]):
                prev = self._state[port]
                for retro_id in range(16):
                    if new_state[retro_id] and not prev[retro_id]:
                        action = RETROPAD_ID_TO_NAME.get(retro_id)
                        if not action:
                            continue
                        for cb in self._press_callbacks:
                            try:
                                cb(port + 1, action)
                            except Exception as e:
                                _log.warning(
                                    "press callback raised: %s", e
                                )

            # Reset combo: START + SELECT held simultaneously for ~2s
            # fires the registered handler (tuner.set_reset_handler →
            # core.reset()). Counter is per-port so a single user
            # holding both buttons on player 1 doesn't trigger reset
            # on player 2's idle pad. Skipped during wizard since the
            # snapshot is held at zero anyway, but explicitly gating
            # avoids a wizard race on the hold counter.
            if (self._reset_handler is not None
                    and not self._capture_active[port]):
                if (new_state[RETRO_DEVICE_ID_JOYPAD_START]
                        and new_state[RETRO_DEVICE_ID_JOYPAD_SELECT]):
                    self._reset_combo_held[port] += 1
                    # Use >= rather than == so a dropped pump tick
                    # (jitter under load) doesn't skip the 500 boundary
                    # and silently miss the reset. The "bump past
                    # threshold" guard below prevents refiring while
                    # the user keeps holding.
                    if self._reset_combo_held[port] >= 500:
                        try:
                            self._reset_handler(port + 1)
                            _log.info(
                                "reset combo fired on port %d "
                                "(START+SELECT held 2s)", port + 1,
                            )
                        except Exception as e:
                            _log.warning(
                                "reset handler raised: %s", e
                            )
                        # Bump past the threshold so we don't refire
                        # while user keeps holding. Reset on release.
                        self._reset_combo_held[port] = 10_000
                else:
                    self._reset_combo_held[port] = 0
            else:
                self._reset_combo_held[port] = 0

            # Snapshot write: skip if wizard is suppressing this
            # port's input. This stops the user's calibration presses
            # from leaking into the running game.
            if not self._capture_active[port]:
                self._state[port] = new_state
            else:
                # Hold the suppressed state at all-zero so the game
                # doesn't see stuck buttons either.
                self._state[port] = [0] * 16

    def _capture_wizard_press(self, port: int, joystick: int,
                              num_buttons: int) -> None:
        """Detect rising-edge presses (raw button OR HAT direction OR
        analog stick threshold crossing) and store the most recent
        for the wizard to consume.

        Buttons are reported as ``{button: idx, direction: None}``;
        HAT/axis directions as ``{button: None, direction: 'UP'|...}``.
        Wizard's d-pad steps key off `direction`; everything else
        keys off `button` (named `usage` on the wire for parity
        with Mac's HID-usage naming).
        """
        # ---- Raw buttons -----------------------------------------
        prev_raw = self.__dict__.setdefault("_prev_raw", {})
        port_prev = prev_raw.setdefault(port, [0] * max(num_buttons, 16))
        if len(port_prev) < num_buttons:
            port_prev.extend([0] * (num_buttons - len(port_prev)))

        for idx in range(num_buttons):
            try:
                pressed = int(self._sdl.SDL_JoystickGetButton(joystick, idx))
            except Exception:
                continue
            if pressed and not port_prev[idx]:
                self._last_press[port + 1] = {
                    "button": idx,
                    "direction": None,
                    "time": time.time(),
                }
                self._bump_version()
                _log.debug(
                    "wizard capture port %d: SDL joystick button %d",
                    port + 1, idx,
                )
            port_prev[idx] = pressed

        # ---- HAT switches (d-pad on most pads) -------------------
        prev_hat_map = self.__dict__.setdefault("_prev_hat", {})
        prev_hats = prev_hat_map.setdefault(port, {})
        try:
            num_hats = int(self._sdl.SDL_JoystickNumHats(joystick))
        except Exception:
            num_hats = 0
        for hat_idx in range(num_hats):
            try:
                cur = int(self._sdl.SDL_JoystickGetHat(joystick, hat_idx))
            except Exception:
                continue
            prev = prev_hats.get(hat_idx, SDL_HAT_CENTERED)
            # New direction press: was centered (or different) → now
            # non-centered. Diagonals (e.g. UP+RIGHT = 3) are
            # ignored — only pure cardinals get captured.
            if cur != prev and cur in _HAT_TO_DIRECTION:
                self._last_press[port + 1] = {
                    "button": None,
                    "direction": _HAT_TO_DIRECTION[cur],
                    "time": time.time(),
                }
                self._bump_version()
                _log.debug(
                    "wizard capture port %d: HAT %d = %s",
                    port + 1, hat_idx, _HAT_TO_DIRECTION[cur],
                )
            prev_hats[hat_idx] = cur

        # ---- Analog axes (stick-as-d-pad on pads with no HAT) ----
        prev_axis_map = self.__dict__.setdefault("_prev_axis_dir", {})
        prev_axes = prev_axis_map.setdefault(port, {})
        try:
            num_axes = int(self._sdl.SDL_JoystickNumAxes(joystick))
        except Exception:
            num_axes = 0
        # Only check the first 2 axes (left stick X/Y) — beyond that
        # are usually right stick + triggers, which the wizard
        # captures via different paths.
        AXIS_THRESH = 16384  # ~50% deflection
        for ax in range(min(num_axes, 2)):
            try:
                val = int(self._sdl.SDL_JoystickGetAxis(joystick, ax))
            except Exception:
                continue
            cur_sign = -1 if val < -AXIS_THRESH else (1 if val > AXIS_THRESH else 0)
            prev_sign = prev_axes.get(ax, 0)
            if cur_sign != 0 and cur_sign != prev_sign:
                if ax == 0:  # X
                    direction = "LEFT" if cur_sign < 0 else "RIGHT"
                else:        # Y
                    direction = "UP" if cur_sign < 0 else "DOWN"
                self._last_press[port + 1] = {
                    "button": None,
                    "direction": direction,
                    "time": time.time(),
                }
                self._bump_version()
                _log.debug(
                    "wizard capture port %d: axis %d = %s",
                    port + 1, ax, direction,
                )
            prev_axes[ax] = cur_sign


def get_input_provider() -> LibretroInputProvider:
    """Convenience accessor for ``LibretroInputProvider.shared()``."""
    return LibretroInputProvider.shared()
