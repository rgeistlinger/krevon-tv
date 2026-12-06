"""Embedded libretro core wrapper — Python equivalent of Mac player's
``LibretroCore.swift``.

What this module is
-------------------
A pure-ctypes wrapper around the libretro C ABI. Loads a core .so via
``ctypes.CDLL``, binds the ``retro_*`` functions and structs, and
exposes a small Python class (``LibretroCore``) that hides the FFI
details behind a friendly API:

  * ``load_core(path)`` — dlopen the .so and bind everything
  * ``load_game(rom_path)`` — handle need_fullpath either way
  * ``start()``                — spin the retro_run loop on a daemon thread
  * ``stop()``                 — stop the run loop, leave game loaded
  * ``unload_game()`` / ``terminate()`` — full teardown
  * ``serialize()`` / ``unserialize(bytes)`` — save state
  * ``latest_frame()``         — most recent framebuffer (for the
                                renderer to grab + upload to GPU)
  * ``set_input_provider(fn)`` — M3 plugs in real input here

What this module is NOT
-----------------------
- Window owner. The caller (M4 integration) hands us frames via
  ``latest_frame()``; the SDL2 window we share with libmpv is owned
  by ``krevon/sdl_window.py``.
- Subprocess. Everything runs in the krevon_player Python process.
  When the run thread is alive, it shares address space with libmpv
  (which is also embedded). Channel changes pause/resume one or the
  other; both never render simultaneously.
- Configurable enough for non-Krevon use. Hardcoded to the assumption
  that we want fullscreen TV-style emulation with a single port-1
  controller for v1. M3 + future work expand the input model.

Threading model
---------------
``LibretroCore`` owns ONE background thread, the "core thread", that
calls ``retro_run`` at the core's reported FPS (e.g. 60.099 NTSC for
NES). The video/audio/input callbacks fire on that thread. The
caller's renderer reads ``latest_frame()`` from any thread; an
RLock protects the buffer swap.

A core MAY only be loaded/unloaded/run on the same thread. The
public methods like ``load_game`` enqueue actions to the core thread
when called externally; from inside callbacks they're already on
the right thread.

License notes
-------------
This wrapper is OUR code. The libretro C ABI is public domain. The
.so loaded at runtime is whoever-installed-it's responsibility (we
recommend ``apt install libretro-nestopia`` etc.). We never bundle
GPL cores.
"""
from __future__ import annotations

import ctypes as C
import hashlib
import logging
import os
import threading
import time
from typing import Callable, Optional, Tuple

_log = logging.getLogger("Krevon.libretro")


# ---------------------------------------------------------------------
# libretro C ABI — constants
# ---------------------------------------------------------------------

# Pixel formats reported by the core via SET_PIXEL_FORMAT.
RETRO_PIXEL_FORMAT_0RGB1555 = 0
RETRO_PIXEL_FORMAT_XRGB8888 = 1
RETRO_PIXEL_FORMAT_RGB565 = 2

# Environment callback IDs — only the ones we handle.
RETRO_ENVIRONMENT_GET_OVERSCAN = 2
RETRO_ENVIRONMENT_GET_CAN_DUPE = 3
RETRO_ENVIRONMENT_GET_SYSTEM_DIRECTORY = 9
RETRO_ENVIRONMENT_SET_PIXEL_FORMAT = 10
RETRO_ENVIRONMENT_SET_INPUT_DESCRIPTORS = 11
RETRO_ENVIRONMENT_GET_VARIABLE = 15
RETRO_ENVIRONMENT_SET_VARIABLES = 16
RETRO_ENVIRONMENT_GET_VARIABLE_UPDATE = 17
RETRO_ENVIRONMENT_SET_SUPPORT_NO_GAME = 18
RETRO_ENVIRONMENT_GET_LIBRETRO_PATH = 19
RETRO_ENVIRONMENT_GET_LOG_INTERFACE = 27
RETRO_ENVIRONMENT_GET_PERF_INTERFACE = 28
RETRO_ENVIRONMENT_GET_SAVE_DIRECTORY = 31
RETRO_ENVIRONMENT_GET_LANGUAGE = 39
RETRO_ENVIRONMENT_GET_AUDIO_VIDEO_ENABLE = 47
RETRO_ENVIRONMENT_GET_INPUT_BITMASKS = (51 | 0x10000)

# Input device classes (passed to retro_input_state_t).
RETRO_DEVICE_NONE = 0
RETRO_DEVICE_JOYPAD = 1
RETRO_DEVICE_MOUSE = 2
RETRO_DEVICE_KEYBOARD = 3

# Joypad button IDs (RETRO_DEVICE_JOYPAD).
RETRO_DEVICE_ID_JOYPAD_B = 0
RETRO_DEVICE_ID_JOYPAD_Y = 1
RETRO_DEVICE_ID_JOYPAD_SELECT = 2
RETRO_DEVICE_ID_JOYPAD_START = 3
RETRO_DEVICE_ID_JOYPAD_UP = 4
RETRO_DEVICE_ID_JOYPAD_DOWN = 5
RETRO_DEVICE_ID_JOYPAD_LEFT = 6
RETRO_DEVICE_ID_JOYPAD_RIGHT = 7
RETRO_DEVICE_ID_JOYPAD_A = 8
RETRO_DEVICE_ID_JOYPAD_X = 9
RETRO_DEVICE_ID_JOYPAD_L = 10
RETRO_DEVICE_ID_JOYPAD_R = 11
RETRO_DEVICE_ID_JOYPAD_L2 = 12
RETRO_DEVICE_ID_JOYPAD_R2 = 13
RETRO_DEVICE_ID_JOYPAD_L3 = 14
RETRO_DEVICE_ID_JOYPAD_R3 = 15

JOYPAD_BUTTON_NAMES = {
    RETRO_DEVICE_ID_JOYPAD_B: "B",
    RETRO_DEVICE_ID_JOYPAD_Y: "Y",
    RETRO_DEVICE_ID_JOYPAD_SELECT: "SELECT",
    RETRO_DEVICE_ID_JOYPAD_START: "START",
    RETRO_DEVICE_ID_JOYPAD_UP: "UP",
    RETRO_DEVICE_ID_JOYPAD_DOWN: "DOWN",
    RETRO_DEVICE_ID_JOYPAD_LEFT: "LEFT",
    RETRO_DEVICE_ID_JOYPAD_RIGHT: "RIGHT",
    RETRO_DEVICE_ID_JOYPAD_A: "A",
    RETRO_DEVICE_ID_JOYPAD_X: "X",
    RETRO_DEVICE_ID_JOYPAD_L: "L",
    RETRO_DEVICE_ID_JOYPAD_R: "R",
}

# ---------------------------------------------------------------------
# libretro C ABI — structs
# ---------------------------------------------------------------------


class retro_system_info(C.Structure):
    _fields_ = [
        ("library_name", C.c_char_p),
        ("library_version", C.c_char_p),
        ("valid_extensions", C.c_char_p),
        ("need_fullpath", C.c_bool),
        ("block_extract", C.c_bool),
    ]


class retro_game_geometry(C.Structure):
    _fields_ = [
        ("base_width", C.c_uint),
        ("base_height", C.c_uint),
        ("max_width", C.c_uint),
        ("max_height", C.c_uint),
        ("aspect_ratio", C.c_float),
    ]


class retro_system_timing(C.Structure):
    _fields_ = [
        ("fps", C.c_double),
        ("sample_rate", C.c_double),
    ]


class retro_system_av_info(C.Structure):
    _fields_ = [
        ("geometry", retro_game_geometry),
        ("timing", retro_system_timing),
    ]


class retro_game_info(C.Structure):
    _fields_ = [
        ("path", C.c_char_p),
        ("data", C.c_void_p),
        ("size", C.c_size_t),
        ("meta", C.c_char_p),
    ]


# ---------------------------------------------------------------------
# Callback function pointer types
# ---------------------------------------------------------------------

retro_environment_t = C.CFUNCTYPE(C.c_bool, C.c_uint, C.c_void_p)
retro_video_refresh_t = C.CFUNCTYPE(None, C.c_void_p, C.c_uint, C.c_uint, C.c_size_t)
retro_audio_sample_t = C.CFUNCTYPE(None, C.c_int16, C.c_int16)
retro_audio_sample_batch_t = C.CFUNCTYPE(C.c_size_t, C.POINTER(C.c_int16), C.c_size_t)
retro_input_poll_t = C.CFUNCTYPE(None)
retro_input_state_t = C.CFUNCTYPE(C.c_int16, C.c_uint, C.c_uint, C.c_uint, C.c_uint)


# ---------------------------------------------------------------------
# Runtime data carried alongside the core
# ---------------------------------------------------------------------


class FrameBuffer:
    """Latest framebuffer captured from the libretro video callback.

    Only the most recent frame is kept — the renderer is expected to
    consume frames as fast as it can; if it can't keep up, we drop
    intermediate frames rather than queueing. Same model the Mac
    player uses.
    """

    __slots__ = ("width", "height", "pitch", "pixel_format", "data", "frame_id")

    def __init__(self) -> None:
        self.width = 0
        self.height = 0
        self.pitch = 0
        self.pixel_format = RETRO_PIXEL_FORMAT_0RGB1555
        self.data: Optional[bytes] = None
        self.frame_id = 0


# ---------------------------------------------------------------------
# Default save / system directories
# ---------------------------------------------------------------------

DEFAULT_DATA_HOME = os.path.expanduser("~/.local/share/krevon/libretro")
SYSTEM_DIR = os.path.join(DEFAULT_DATA_HOME, "system")
SAVE_DIR = os.path.join(DEFAULT_DATA_HOME, "saves")
STATE_DIR = os.path.join(DEFAULT_DATA_HOME, "states")


def _ensure_dirs() -> None:
    for d in (SYSTEM_DIR, SAVE_DIR, STATE_DIR):
        os.makedirs(d, exist_ok=True)


def _sha1_of_file(path: str) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def state_path_for_rom(rom_path: str) -> str:
    """Return ``<STATE_DIR>/<sha1-of-ROM>.state``.

    Mirrors the Mac player's keying. ROM-content SHA, NOT path SHA, so
    the same ROM at different paths shares a save state and a moved
    file doesn't lose progress.
    """
    _ensure_dirs()
    sha = _sha1_of_file(rom_path)
    return os.path.join(STATE_DIR, f"{sha}.state")


def sram_path_for_rom(rom_path: str) -> str:
    """Return ``<SAVE_DIR>/<sha1-of-ROM>.sram`` — sidecar for
    battery-backed cartridge SRAM (RETRO_MEMORY_SAVE_RAM).

    SRAM is the authentic-console persistence channel (Zelda, FF,
    Pokémon, etc.). It survives tune-out the same way the cart's
    battery survives the console powering off. Full save-state
    snapshots are a separate, optional mechanism via
    state_path_for_rom — those are off by default; SRAM is always on.
    """
    _ensure_dirs()
    sha = _sha1_of_file(rom_path)
    return os.path.join(SAVE_DIR, f"{sha}.sram")


# libretro memory-type IDs (from libretro.h).
RETRO_MEMORY_SAVE_RAM = 0
RETRO_MEMORY_RTC = 1
RETRO_MEMORY_SYSTEM_RAM = 2
RETRO_MEMORY_VIDEO_RAM = 3


# ---------------------------------------------------------------------
# Core wrapper
# ---------------------------------------------------------------------

InputProviderFn = Callable[[int, int, int, int], int]
"""Signature of an input provider: (port, device, index, button_id) -> int16.

Mirrors libretro's retro_input_state_t. M3 will plug an SDL2-fed
implementation in here; M2 default is a no-op that always returns 0.
"""


def _default_input_provider(port: int, device: int, index: int, button_id: int) -> int:
    return 0


class LibretroCore:
    """Wraps a single libretro core .so + an optional loaded game.

    Lifecycle:
        c = LibretroCore()
        c.load_core("/usr/lib/.../nestopia_libretro.so")
        c.load_game("/path/to/rom.nes")
        c.start()              # spins retro_run on background thread
        ...
        c.stop()               # halt run loop (game stays loaded)
        c.unload_game()        # retro_unload_game
        c.terminate()          # retro_deinit + dlclose
    """

    def __init__(self) -> None:
        self._core: Optional[C.CDLL] = None
        self._core_path: Optional[str] = None
        self._game_path: Optional[str] = None
        self._game_buffer: Optional[bytes] = None  # held to keep ROM bytes alive
        self._av: Optional[retro_system_av_info] = None
        self._sys: Optional[retro_system_info] = None

        self._frame = FrameBuffer()
        self._frame_lock = threading.RLock()

        self._audio_buffers: list = []
        self._audio_lock = threading.Lock()
        self._audio_consumer: Optional[Callable[[bytes], None]] = None
        # Pixel format tracked here too because the env callback runs
        # before we have an av_info; renderer needs it to map to SDL.
        self._pixel_format = RETRO_PIXEL_FORMAT_0RGB1555

        self._input_provider: InputProviderFn = _default_input_provider

        # Hold strong refs to the CFUNCTYPE-wrapped callbacks for the
        # lifetime of the core. ctypes does NOT keep them alive
        # automatically — the GC would otherwise collect them and the
        # core would call into freed memory, segfaulting on the next
        # retro_run.
        self._cb_env = None
        self._cb_video = None
        self._cb_audio_sample = None
        self._cb_audio_batch = None
        self._cb_input_poll = None
        self._cb_input_state = None

        self._run_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        # System + save dir paths handed to the core, encoded once and
        # held alive so the c_char_p the env callback returns isn't
        # freed mid-call.
        _ensure_dirs()
        self._system_dir_b = SYSTEM_DIR.encode("utf-8")
        self._save_dir_b = SAVE_DIR.encode("utf-8")

    # ------------- core / game lifecycle -------------

    def load_core(self, core_path: str) -> None:
        if self._core is not None:
            raise RuntimeError("Core already loaded — terminate() first")
        _log.info("loading core: %s", core_path)
        core = C.CDLL(core_path)

        # Bind argtypes/restypes for everything we'll call. ctypes
        # does the right thing without these but we want explicit
        # marshalling correctness.
        core.retro_init.restype = None
        core.retro_init.argtypes = []
        core.retro_deinit.restype = None
        core.retro_deinit.argtypes = []
        core.retro_get_system_info.restype = None
        core.retro_get_system_info.argtypes = [C.POINTER(retro_system_info)]
        core.retro_get_system_av_info.restype = None
        core.retro_get_system_av_info.argtypes = [C.POINTER(retro_system_av_info)]
        core.retro_set_environment.restype = None
        core.retro_set_environment.argtypes = [retro_environment_t]
        core.retro_set_video_refresh.restype = None
        core.retro_set_video_refresh.argtypes = [retro_video_refresh_t]
        core.retro_set_audio_sample.restype = None
        core.retro_set_audio_sample.argtypes = [retro_audio_sample_t]
        core.retro_set_audio_sample_batch.restype = None
        core.retro_set_audio_sample_batch.argtypes = [retro_audio_sample_batch_t]
        core.retro_set_input_poll.restype = None
        core.retro_set_input_poll.argtypes = [retro_input_poll_t]
        core.retro_set_input_state.restype = None
        core.retro_set_input_state.argtypes = [retro_input_state_t]
        core.retro_load_game.restype = C.c_bool
        core.retro_load_game.argtypes = [C.POINTER(retro_game_info)]
        core.retro_unload_game.restype = None
        core.retro_unload_game.argtypes = []
        core.retro_run.restype = None
        core.retro_run.argtypes = []
        # Controller port device assignment. Without an explicit call
        # to retro_set_controller_port_device, some cores (Nestopia
        # confirmed) treat every port as RETRO_DEVICE_NONE and never
        # invoke retro_input_state — the game renders but stays
        # unresponsive forever. RetroArch sets this at startup; we do
        # the same for ports 0 + 1 in load_game once av_info is up.
        core.retro_set_controller_port_device.restype = None
        core.retro_set_controller_port_device.argtypes = [C.c_uint, C.c_uint]
        # Save state
        core.retro_serialize_size.restype = C.c_size_t
        core.retro_serialize_size.argtypes = []
        core.retro_serialize.restype = C.c_bool
        core.retro_serialize.argtypes = [C.c_void_p, C.c_size_t]
        core.retro_unserialize.restype = C.c_bool
        core.retro_unserialize.argtypes = [C.c_void_p, C.c_size_t]
        # SRAM access — battery-backed cartridge save memory. The
        # core hands us a pointer into its own emulated RAM; we
        # copy bytes in/out around tune transitions.
        core.retro_get_memory_data.restype = C.c_void_p
        core.retro_get_memory_data.argtypes = [C.c_uint]
        core.retro_get_memory_size.restype = C.c_size_t
        core.retro_get_memory_size.argtypes = [C.c_uint]
        # Reset — used by START+SELECT combo eventually
        core.retro_reset.restype = None
        core.retro_reset.argtypes = []

        self._core = core
        self._core_path = core_path

        # Build + retain the callback closures.
        self._cb_env = retro_environment_t(self._on_environment)
        self._cb_video = retro_video_refresh_t(self._on_video_refresh)
        self._cb_audio_sample = retro_audio_sample_t(self._on_audio_sample)
        self._cb_audio_batch = retro_audio_sample_batch_t(self._on_audio_batch)
        self._cb_input_poll = retro_input_poll_t(self._on_input_poll)
        self._cb_input_state = retro_input_state_t(self._on_input_state)

        # Environment FIRST — some cores inspect it during retro_init.
        core.retro_set_environment(self._cb_env)
        core.retro_init()

        sys_info = retro_system_info()
        core.retro_get_system_info(C.byref(sys_info))
        self._sys = sys_info
        _log.info(
            "core ready: %s v%s (exts=%s, need_fullpath=%s)",
            sys_info.library_name.decode("utf-8", "replace"),
            sys_info.library_version.decode("utf-8", "replace"),
            sys_info.valid_extensions.decode("utf-8", "replace"),
            sys_info.need_fullpath,
        )

        # Wire the rest of the callbacks NOW so retro_load_game can
        # invoke them during load.
        core.retro_set_video_refresh(self._cb_video)
        core.retro_set_audio_sample(self._cb_audio_sample)
        core.retro_set_audio_sample_batch(self._cb_audio_batch)
        core.retro_set_input_poll(self._cb_input_poll)
        core.retro_set_input_state(self._cb_input_state)

    def load_game(self, rom_path: str) -> None:
        if self._core is None:
            raise RuntimeError("load_core() first")
        if self._sys is None:
            raise RuntimeError("system info missing — internal bug")
        if self._game_path is not None:
            raise RuntimeError("Game already loaded — unload_game() first")

        _log.info("loading game: %s", rom_path)

        if self._sys.need_fullpath:
            # Core wants the path; doesn't access bytes itself. Pass
            # data=NULL/size=0.
            game = retro_game_info(
                path=rom_path.encode("utf-8"),
                data=None,
                size=0,
                meta=None,
            )
            ok = self._core.retro_load_game(C.byref(game))
        else:
            with open(rom_path, "rb") as fp:
                rom_bytes = fp.read()
            # Hold the byte buffer for the lifetime of the loaded game.
            buf = (C.c_ubyte * len(rom_bytes)).from_buffer_copy(rom_bytes)
            self._game_buffer = (rom_bytes, buf)  # tuple keeps both alive
            game = retro_game_info(
                path=rom_path.encode("utf-8"),
                data=C.cast(buf, C.c_void_p),
                size=len(rom_bytes),
                meta=None,
            )
            ok = self._core.retro_load_game(C.byref(game))

        if not ok:
            self._game_buffer = None
            raise RuntimeError(f"retro_load_game failed for {rom_path}")

        av = retro_system_av_info()
        self._core.retro_get_system_av_info(C.byref(av))
        self._av = av
        _log.info(
            "game loaded; %ux%u @ %.3f fps, audio %.0f Hz",
            av.geometry.base_width, av.geometry.base_height,
            av.timing.fps, av.timing.sample_rate,
        )
        # Tell the core which input device sits on each port. WITHOUT
        # this Nestopia (and likely other cores) treat every port as
        # RETRO_DEVICE_NONE and never call our retro_input_state
        # callback — the game renders but no buttons reach it. We
        # provision JOYPAD on ports 0 + 1 (NES/SNES 2-player coverage);
        # 4-player adapters can extend later.
        for port in (0, 1):
            try:
                self._core.retro_set_controller_port_device(port, RETRO_DEVICE_JOYPAD)
            except Exception as e:
                _log.warning("retro_set_controller_port_device(%d) raised: %s",
                             port, e)
        _log.info("controller ports 0+1 set to RETRO_DEVICE_JOYPAD")
        self._game_path = rom_path

    def unload_game(self) -> None:
        if self._core is None or self._game_path is None:
            return
        self.stop()
        try:
            self._core.retro_unload_game()
        finally:
            self._game_path = None
            self._game_buffer = None
            self._av = None
            with self._frame_lock:
                self._frame = FrameBuffer()
            with self._audio_lock:
                self._audio_buffers.clear()

    def terminate(self) -> None:
        try:
            self.unload_game()
        except Exception:
            pass
        if self._core is not None:
            try:
                self._core.retro_deinit()
            except Exception as e:
                _log.warning("retro_deinit raised: %s", e)
        self._core = None
        self._core_path = None
        self._sys = None
        # Drop callback refs LAST so they outlive any in-flight call
        # the core may be making during deinit.
        self._cb_env = None
        self._cb_video = None
        self._cb_audio_sample = None
        self._cb_audio_batch = None
        self._cb_input_poll = None
        self._cb_input_state = None

    # ------------- run loop -------------

    def start(self) -> None:
        if self._core is None or self._game_path is None:
            raise RuntimeError("load_core() + load_game() first")
        if self._run_thread is not None and self._run_thread.is_alive():
            return
        self._stop_event.clear()
        self._run_thread = threading.Thread(
            target=self._run_loop, name="Krevon-Libretro-Run", daemon=True,
        )
        self._run_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        t = self._run_thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        self._run_thread = None

    def _run_loop(self) -> None:
        # Pace at the core's reported FPS. This is a simple
        # sleep-to-deadline loop; M4 may upgrade to a vsync-aligned
        # wait if frame timing matters more than CPU efficiency.
        if self._av is None or self._core is None:
            return
        target_fps = max(1.0, float(self._av.timing.fps))
        period = 1.0 / target_fps
        next_tick = time.monotonic()
        _log.info("retro_run loop starting at %.2f fps", target_fps)
        while not self._stop_event.is_set():
            try:
                self._core.retro_run()
            except Exception as e:
                _log.exception("retro_run raised: %s — stopping loop", e)
                break
            next_tick += period
            slack = next_tick - time.monotonic()
            if slack > 0:
                # Don't sleep the full period if we're already late;
                # try to catch up. If we're way behind, reset.
                time.sleep(slack)
            elif slack < -0.5:
                next_tick = time.monotonic()
        _log.info("retro_run loop exited")

    def reset(self) -> None:
        if self._core is None or self._game_path is None:
            return
        self._core.retro_reset()

    # ------------- save state -------------

    def serialize(self) -> bytes:
        if self._core is None or self._game_path is None:
            raise RuntimeError("no game loaded")
        size = int(self._core.retro_serialize_size())
        if size <= 0:
            raise RuntimeError("retro_serialize_size returned 0 — core says no save state")
        buf = (C.c_ubyte * size)()
        if not self._core.retro_serialize(C.cast(buf, C.c_void_p), size):
            raise RuntimeError("retro_serialize failed")
        return bytes(buf)

    def unserialize(self, data: bytes) -> None:
        if self._core is None or self._game_path is None:
            raise RuntimeError("no game loaded")
        size = len(data)
        buf = (C.c_ubyte * size).from_buffer_copy(data)
        if not self._core.retro_unserialize(C.cast(buf, C.c_void_p), size):
            raise RuntimeError("retro_unserialize failed")

    def save_state_to_default_path(self) -> Optional[str]:
        if self._game_path is None:
            return None
        out_path = state_path_for_rom(self._game_path)
        try:
            data = self.serialize()
        except Exception as e:
            _log.warning("save_state: serialize failed: %s", e)
            return None
        try:
            tmp = out_path + ".tmp"
            with open(tmp, "wb") as fp:
                fp.write(data)
            os.replace(tmp, out_path)
            _log.info("save_state: wrote %d bytes to %s", len(data), out_path)
            return out_path
        except OSError as e:
            _log.warning("save_state: write to %s failed: %s", out_path, e)
            return None

    def restore_state_from_default_path(self) -> bool:
        if self._game_path is None:
            return False
        in_path = state_path_for_rom(self._game_path)
        if not os.path.isfile(in_path):
            return False
        try:
            with open(in_path, "rb") as fp:
                data = fp.read()
            self.unserialize(data)
            _log.info("save_state: restored %d bytes from %s", len(data), in_path)
            return True
        except Exception as e:
            _log.warning("save_state: restore from %s failed: %s", in_path, e)
            return False

    # ------------- SRAM (battery-backed cartridge save) -------------
    #
    # libretro's RETRO_MEMORY_SAVE_RAM is the cartridge's persistent
    # save memory (Zelda, FF, Pokémon, etc.). Authentic-console
    # behavior: it persists across power-off because the cartridge
    # has a battery. We mirror that by copying the bytes to a sidecar
    # `.sram` file on tune-out and restoring them on tune-in (after
    # retro_load_game has allocated the region, before the first
    # retro_run that would clobber an empty load).

    def save_sram_to_default_path(self) -> Optional[str]:
        """Write the core's RETRO_MEMORY_SAVE_RAM region to the
        SHA-keyed sidecar path. Returns the path on success, None
        if there's no SRAM region (most arcade cores, audio cores)
        or on I/O failure."""
        if self._core is None or self._game_path is None:
            return None
        try:
            size = int(self._core.retro_get_memory_size(RETRO_MEMORY_SAVE_RAM))
        except Exception as e:
            _log.debug("sram: get_memory_size raised: %s", e)
            return None
        if size <= 0:
            return None  # core has no SRAM (e.g. Pac-Man)
        try:
            ptr = self._core.retro_get_memory_data(RETRO_MEMORY_SAVE_RAM)
        except Exception as e:
            _log.debug("sram: get_memory_data raised: %s", e)
            return None
        if not ptr:
            return None
        try:
            buf = (C.c_ubyte * size).from_address(int(ptr))
            data = bytes(buf)
        except Exception as e:
            _log.warning("sram: copy from core memory failed: %s", e)
            return None
        out_path = sram_path_for_rom(self._game_path)
        try:
            tmp = out_path + ".tmp"
            with open(tmp, "wb") as fp:
                fp.write(data)
            os.replace(tmp, out_path)
            _log.info("sram: wrote %d bytes to %s", size, out_path)
            return out_path
        except OSError as e:
            _log.warning("sram: write to %s failed: %s", out_path, e)
            return None

    def restore_sram_from_default_path(self) -> bool:
        """Copy a previously-saved sidecar `.sram` into the core's
        RETRO_MEMORY_SAVE_RAM region. MUST be called AFTER
        retro_load_game (when the SRAM region is allocated) and
        BEFORE start() / first retro_run (which would otherwise
        write back its own empty SRAM and clobber any saved file)."""
        if self._core is None or self._game_path is None:
            return False
        in_path = sram_path_for_rom(self._game_path)
        if not os.path.isfile(in_path):
            return False  # no prior save — fresh cartridge
        try:
            with open(in_path, "rb") as fp:
                data = fp.read()
        except OSError as e:
            _log.warning("sram: read %s failed: %s", in_path, e)
            return False
        try:
            size = int(self._core.retro_get_memory_size(RETRO_MEMORY_SAVE_RAM))
        except Exception as e:
            _log.debug("sram: get_memory_size raised: %s", e)
            return False
        if size <= 0:
            return False
        if len(data) != size:
            # Mismatched sizes can happen if the core's SRAM layout
            # changes across versions, or if the file was truncated.
            # Truncate / zero-pad to match the core's view so we
            # still get something (better than refusing to load
            # entirely and losing the user's saves).
            _log.warning(
                "sram: file size %d != core region %d for %s; clipping",
                len(data), size, in_path,
            )
            if len(data) > size:
                data = data[:size]
            else:
                data = data + b"\x00" * (size - len(data))
        try:
            ptr = self._core.retro_get_memory_data(RETRO_MEMORY_SAVE_RAM)
        except Exception as e:
            _log.debug("sram: get_memory_data raised: %s", e)
            return False
        if not ptr:
            return False
        try:
            C.memmove(C.c_void_p(int(ptr)), data, len(data))
            _log.info("sram: restored %d bytes from %s", len(data), in_path)
            return True
        except Exception as e:
            _log.warning("sram: memmove into core failed: %s", e)
            return False

    # ------------- callback handlers -------------

    def _on_environment(self, cmd: int, data) -> bool:
        # Only handle the cmds we need. Returning False for unknown
        # cmds is the right move; the core treats it as "not supported"
        # and adapts. (See git log for the diagnostic that surveyed
        # which commands Nestopia asks for during init — none of the
        # unhandled ones turned out to be load-bearing.)
        if cmd == RETRO_ENVIRONMENT_SET_PIXEL_FORMAT:
            ptr = C.cast(data, C.POINTER(C.c_int))
            fmt = ptr[0]
            self._pixel_format = fmt
            _log.info("env: SET_PIXEL_FORMAT = %d", fmt)
            return True
        if cmd == RETRO_ENVIRONMENT_GET_SYSTEM_DIRECTORY:
            ptr = C.cast(data, C.POINTER(C.c_char_p))
            ptr[0] = self._system_dir_b
            return True
        if cmd == RETRO_ENVIRONMENT_GET_SAVE_DIRECTORY:
            ptr = C.cast(data, C.POINTER(C.c_char_p))
            ptr[0] = self._save_dir_b
            return True
        if cmd == RETRO_ENVIRONMENT_GET_CAN_DUPE:
            ptr = C.cast(data, C.POINTER(C.c_bool))
            ptr[0] = True
            return True
        if cmd == RETRO_ENVIRONMENT_GET_OVERSCAN:
            ptr = C.cast(data, C.POINTER(C.c_bool))
            ptr[0] = False
            return True
        if cmd == RETRO_ENVIRONMENT_GET_LIBRETRO_PATH:
            if self._core_path:
                ptr = C.cast(data, C.POINTER(C.c_char_p))
                ptr[0] = self._core_path.encode("utf-8")
                return True
        # Anything else: politely decline.
        return False

    def _on_video_refresh(self, data, width: int, height: int, pitch: int) -> None:
        if not data:
            # NULL frame = "duplicate the last one"; honor that by
            # leaving _frame untouched and bumping frame_id so the
            # renderer knows pacing continues.
            with self._frame_lock:
                self._frame.frame_id += 1
            return
        n = pitch * height
        # from_address copies-in via bytes() below; the core's buffer
        # is only valid during this call.
        raw = (C.c_ubyte * n).from_address(data)
        snapshot = bytes(raw)
        with self._frame_lock:
            self._frame.width = int(width)
            self._frame.height = int(height)
            self._frame.pitch = int(pitch)
            self._frame.pixel_format = self._pixel_format
            self._frame.data = snapshot
            self._frame.frame_id += 1

    def _on_audio_sample(self, left: int, right: int) -> None:
        # Singular audio sample callback. Cores almost always use the
        # batch path; this exists only because libretro requires it
        # to be set. Just pack into one tiny chunk for the consumer.
        consumer = self._audio_consumer
        if consumer is None:
            return
        try:
            payload = int(left).to_bytes(2, "little", signed=True) + \
                      int(right).to_bytes(2, "little", signed=True)
            consumer(payload)
        except Exception:
            pass

    def _on_audio_batch(self, data, frames: int) -> int:
        consumer = self._audio_consumer
        if consumer is None or frames <= 0:
            return frames
        n_bytes = frames * 2 * 2  # 2 channels, int16
        raw = (C.c_ubyte * n_bytes).from_address(C.addressof(data.contents))
        try:
            consumer(bytes(raw))
        except Exception as e:
            _log.warning("audio consumer raised: %s", e)
        return frames

    def _on_input_poll(self) -> None:
        # Caller's input provider is responsible for any polling work
        # (we do it in retro_input_state_t directly). Nothing to do.
        return

    def _on_input_state(self, port: int, device: int, index: int, button_id: int) -> int:
        try:
            return int(self._input_provider(port, device, index, button_id))
        except Exception as e:
            _log.debug("input provider raised: %s", e)
            return 0

    # ------------- public surface for renderer / input wiring -------------

    def latest_frame(self) -> FrameBuffer:
        """Return a snapshot of the most recent video frame.

        The returned object is a NEW FrameBuffer, safe to read without
        holding the internal lock.
        """
        with self._frame_lock:
            f = self._frame
            out = FrameBuffer()
            out.width = f.width
            out.height = f.height
            out.pitch = f.pitch
            out.pixel_format = f.pixel_format
            out.data = f.data
            out.frame_id = f.frame_id
            return out

    def set_input_provider(self, fn: InputProviderFn) -> None:
        """Plug an input source. M3 will call this with an SDL2-fed
        function that maps gamepad state to libretro button IDs."""
        self._input_provider = fn or _default_input_provider

    def set_audio_consumer(self, fn: Optional[Callable[[bytes], None]]) -> None:
        """Plug an audio sink. Called with raw int16 stereo PCM bytes
        as the core produces them. M2 default is None — audio is
        dropped on the floor. M4 will hand in an SDL_QueueAudio wrapper."""
        self._audio_consumer = fn

    def system_av_info(self) -> Optional[retro_system_av_info]:
        return self._av

    def system_info(self) -> Optional[retro_system_info]:
        return self._sys

    def core_path(self) -> Optional[str]:
        return self._core_path

    def game_path(self) -> Optional[str]:
        return self._game_path
