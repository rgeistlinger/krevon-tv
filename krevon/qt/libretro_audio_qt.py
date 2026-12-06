"""SDL2 audio sink for libretro cores.

Phase 5 c5 of the Linux Qt player port. Companion to
``libretro_input.py`` (which is the SDL2 input source). Mac player
uses AVAudioEngine in ``LibretroAudio.swift``; on Linux we go through
SDL2's audio device API (which under the hood uses PulseAudio /
PipeWire / ALSA depending on what the box has).

Lifecycle
---------
One instance per emulator session — created in
``tuner._tune_emulator_station`` after ``core.load_game`` returns
av_info, used until tune-away, then ``stop()`` releases the device::

    audio = LibretroAudio()
    audio.start(sample_rate=int(av.timing.sample_rate))
    core.set_audio_consumer(audio.queue)
    ...
    audio.stop()

The audio_consumer callback fires on the libretro run thread.
``SDL_QueueAudio`` is thread-safe in SDL2 ≥ 2.0.4 so we just push
bytes inline — no extra ringbuffer / hand-off needed.

Format assumptions
------------------
libretro cores emit signed 16-bit interleaved stereo (``int16_t L,
int16_t R, …``) at the rate reported in ``retro_system_av_info.timing
.sample_rate`` (typically 48000 for newer cores, 44100 for some). We
hand SDL exactly this format and let SDL handle the resample to the
device's preferred rate via ``SDL_AUDIO_ALLOW_FREQUENCY_CHANGE``.

Backpressure
------------
If a frame backs up (game runs faster than realtime, or the system
audio sink stutters), SDL_GetQueuedAudioSize grows. We cap the
queue at ~250 ms of audio and drop excess to keep latency bounded.
The user notices a brief audio glitch — better than ever-growing
lag between video and sound.
"""
from __future__ import annotations

import ctypes as C
import logging
from typing import Optional

_log = logging.getLogger("Krevon.qt.libretro_audio")


# ---------------------------------------------------------------------
# SDL2 constants we use
# ---------------------------------------------------------------------

SDL_INIT_AUDIO = 0x00000010

# AUDIO_S16LSB — signed 16-bit little-endian (matches libretro's
# native sample format).
AUDIO_S16LSB = 0x8010

# Allow SDL to resample if the device's natural rate differs from
# what libretro emits.
SDL_AUDIO_ALLOW_FREQUENCY_CHANGE = 0x00000001
SDL_AUDIO_ALLOW_FORMAT_CHANGE = 0x00000002
SDL_AUDIO_ALLOW_CHANNELS_CHANGE = 0x00000004
SDL_AUDIO_ALLOW_ANY_CHANGE = 0x00000007

# Default desired buffer size in samples. 1024 ≈ 21 ms at 48 kHz —
# small enough that input-to-sound latency is unnoticeable, large
# enough that ALSA / PA can keep up without underruns on idle CPU.
DEFAULT_BUFFER_SAMPLES = 1024

# Cap at ~250 ms so a stutter doesn't accumulate seconds of lag.
# 48000 Hz * 2 channels * 2 bytes/sample * 0.25 s = 48000 bytes.
QUEUE_CAP_BYTES = 48000


# ---------------------------------------------------------------------
# SDL_AudioSpec — minimal subset (we only use the input fields we
# care about; SDL writes back the obtained spec into a separate
# struct we also pass).
# ---------------------------------------------------------------------


class _SDL_AudioSpec(C.Structure):
    _fields_ = [
        ("freq",     C.c_int),
        ("format",   C.c_uint16),
        ("channels", C.c_uint8),
        ("silence",  C.c_uint8),
        ("samples",  C.c_uint16),
        ("padding",  C.c_uint16),
        ("size",     C.c_uint32),
        ("callback", C.c_void_p),  # NULL — we use SDL_QueueAudio
        ("userdata", C.c_void_p),
    ]


def _load_sdl() -> C.CDLL:
    candidates = ("libSDL2-2.0.so.0", "libSDL2.so", "libSDL2-2.0.so")
    last_err = None
    for name in candidates:
        try:
            return C.CDLL(name)
        except OSError as e:
            last_err = e
    raise OSError(
        f"libSDL2 not found (tried {candidates}). "
        f"Install with: apt install libsdl2-2.0-0. Last: {last_err}"
    )


# ---------------------------------------------------------------------
# Audio sink
# ---------------------------------------------------------------------


class LibretroAudio:
    """Per-session SDL2 audio device wrapper.

    Construction is cheap (no SDL calls). ``start()`` opens the
    device + unpauses; ``queue()`` is the libretro audio_consumer;
    ``stop()`` closes the device and releases the SDL audio sub-
    system if we were the last user.
    """

    # Class-level so we only init/quit the audio subsystem once
    # process-wide regardless of how many sessions come and go.
    _sdl_ref: Optional[C.CDLL] = None
    _audio_subsystem_users: int = 0

    def __init__(self) -> None:
        self._device_id: int = 0
        self._channels: int = 2
        self._format: int = AUDIO_S16LSB
        self._freq: int = 48000
        self._dropped_bytes: int = 0
        self._queued_total: int = 0

    # ------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------

    def start(self, sample_rate: int = 48000, channels: int = 2) -> bool:
        """Open the default audio device for output. Returns False
        on any failure — caller should treat the game as silent
        rather than aborting the tune (mute > no game)."""
        if self._device_id:
            return True
        try:
            sdl = self._ensure_sdl()
            self._init_audio_subsystem(sdl)
        except OSError as e:
            _log.warning("audio: SDL2 unavailable: %s", e)
            return False

        desired = _SDL_AudioSpec()
        desired.freq = int(sample_rate)
        desired.format = AUDIO_S16LSB
        desired.channels = int(channels)
        desired.silence = 0
        desired.samples = DEFAULT_BUFFER_SAMPLES
        desired.padding = 0
        desired.size = 0
        desired.callback = None
        desired.userdata = None

        obtained = _SDL_AudioSpec()

        device_id = sdl.SDL_OpenAudioDevice(
            None,                              # default device
            0,                                 # iscapture = 0 (output)
            C.byref(desired),
            C.byref(obtained),
            SDL_AUDIO_ALLOW_FREQUENCY_CHANGE,
        )
        if device_id == 0:
            err = sdl.SDL_GetError()
            _log.warning(
                "SDL_OpenAudioDevice failed: %s",
                err.decode("utf-8", "replace") if err else "(no msg)",
            )
            self._release_audio_subsystem(sdl)
            return False

        self._device_id = int(device_id)
        self._freq = int(obtained.freq)
        self._channels = int(obtained.channels)
        self._format = int(obtained.format)
        # Unpause — SDL devices open in paused state.
        sdl.SDL_PauseAudioDevice(self._device_id, 0)
        _log.info(
            "audio: device %d opened — %d Hz, %d ch, fmt=0x%04x, "
            "buffer=%d samples",
            self._device_id, self._freq, self._channels, self._format,
            int(obtained.samples),
        )
        return True

    def stop(self) -> None:
        if not self._device_id:
            return
        sdl = self._sdl_ref
        if sdl is not None:
            try:
                sdl.SDL_PauseAudioDevice(self._device_id, 1)
                sdl.SDL_ClearQueuedAudio(self._device_id)
                sdl.SDL_CloseAudioDevice(self._device_id)
            except Exception as e:
                _log.warning("audio: shutdown raised: %s", e)
            self._release_audio_subsystem(sdl)
        if self._dropped_bytes:
            _log.info(
                "audio: session ended — queued=%d bytes, dropped=%d "
                "bytes due to backpressure",
                self._queued_total, self._dropped_bytes,
            )
        else:
            _log.info(
                "audio: session ended — queued=%d bytes, no drops",
                self._queued_total,
            )
        self._device_id = 0
        self._dropped_bytes = 0
        self._queued_total = 0

    # ------------------------------------------------------------
    # The libretro audio_consumer callback
    # ------------------------------------------------------------

    def queue(self, data: bytes) -> None:
        """Push raw PCM bytes (int16 stereo LE) into the device.
        Called from the libretro run thread at frame rate."""
        if not self._device_id or not data:
            return
        sdl = self._sdl_ref
        if sdl is None:
            return
        try:
            queued = int(sdl.SDL_GetQueuedAudioSize(self._device_id))
        except Exception:
            queued = 0
        if queued > QUEUE_CAP_BYTES:
            # Backpressure: drop this batch to keep latency bounded.
            self._dropped_bytes += len(data)
            return
        try:
            buf = (C.c_ubyte * len(data)).from_buffer_copy(data)
            rc = sdl.SDL_QueueAudio(
                self._device_id, buf, C.c_uint32(len(data))
            )
            if rc != 0:
                err = sdl.SDL_GetError()
                _log.warning(
                    "SDL_QueueAudio failed: %s",
                    err.decode("utf-8", "replace") if err else "(no msg)",
                )
                return
            self._queued_total += len(data)
        except Exception as e:
            _log.warning("audio: queue raised: %s", e)

    # ------------------------------------------------------------
    # SDL bring-up — shared across class instances
    # ------------------------------------------------------------

    @classmethod
    def _ensure_sdl(cls) -> C.CDLL:
        if cls._sdl_ref is None:
            sdl = _load_sdl()
            sdl.SDL_Init.argtypes = [C.c_uint32]
            sdl.SDL_Init.restype = C.c_int
            sdl.SDL_InitSubSystem.argtypes = [C.c_uint32]
            sdl.SDL_InitSubSystem.restype = C.c_int
            sdl.SDL_QuitSubSystem.argtypes = [C.c_uint32]
            sdl.SDL_QuitSubSystem.restype = None
            sdl.SDL_GetError.argtypes = []
            sdl.SDL_GetError.restype = C.c_char_p
            sdl.SDL_OpenAudioDevice.argtypes = [
                C.c_char_p, C.c_int,
                C.POINTER(_SDL_AudioSpec), C.POINTER(_SDL_AudioSpec),
                C.c_int,
            ]
            sdl.SDL_OpenAudioDevice.restype = C.c_uint32
            sdl.SDL_CloseAudioDevice.argtypes = [C.c_uint32]
            sdl.SDL_CloseAudioDevice.restype = None
            sdl.SDL_PauseAudioDevice.argtypes = [C.c_uint32, C.c_int]
            sdl.SDL_PauseAudioDevice.restype = None
            sdl.SDL_QueueAudio.argtypes = [C.c_uint32, C.c_void_p, C.c_uint32]
            sdl.SDL_QueueAudio.restype = C.c_int
            sdl.SDL_GetQueuedAudioSize.argtypes = [C.c_uint32]
            sdl.SDL_GetQueuedAudioSize.restype = C.c_uint32
            sdl.SDL_ClearQueuedAudio.argtypes = [C.c_uint32]
            sdl.SDL_ClearQueuedAudio.restype = None
            cls._sdl_ref = sdl
        return cls._sdl_ref

    @classmethod
    def _init_audio_subsystem(cls, sdl: C.CDLL) -> None:
        if cls._audio_subsystem_users == 0:
            rc = sdl.SDL_InitSubSystem(SDL_INIT_AUDIO)
            if rc != 0:
                err = sdl.SDL_GetError()
                raise OSError(
                    f"SDL_InitSubSystem(AUDIO) failed: "
                    f"{err.decode('utf-8', 'replace') if err else 'unknown'}"
                )
        cls._audio_subsystem_users += 1

    @classmethod
    def _release_audio_subsystem(cls, sdl: C.CDLL) -> None:
        cls._audio_subsystem_users = max(0, cls._audio_subsystem_users - 1)
        if cls._audio_subsystem_users == 0:
            try:
                sdl.SDL_QuitSubSystem(SDL_INIT_AUDIO)
            except Exception:
                pass
