"""Windows' master volume, read and set directly (2026-11-30).

The player changed the Windows volume by pressing the keyboard's volume
keys for the remote. Windows then showed its own volume pop-up and
Krevon never learned the level, so the Windows player had no volume bar
of its own ("i like on linux that volume up/down shows the little overlay
inside krevon. windows client doesnt have that?"). Here the level is read
and set on the default playback device's endpoint volume — what the
taskbar's volume slider shows — through Core Audio's IAudioEndpointVolume,
called with plain ctypes (no packages).
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Tuple

_CLSCTX_ALL = 0x17
_E_RENDER, _E_CONSOLE = 0, 0


class _GUID(ctypes.Structure):
    _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD),
                ("d3", wintypes.WORD), ("d4", ctypes.c_ubyte * 8)]

    @classmethod
    def of(cls, text: str) -> "_GUID":
        import uuid
        b = uuid.UUID(text).bytes_le
        g = cls()
        ctypes.memmove(ctypes.byref(g), b, 16)
        return g


_CLSID_MMDeviceEnumerator = _GUID.of("BCDE0395-E52F-467C-8E3D-C4579291692E")
_IID_IMMDeviceEnumerator = _GUID.of("A95664D2-9614-4F35-A746-DE8DB63617E6")
_IID_IAudioEndpointVolume = _GUID.of("5CDF2C82-841E-4546-9722-0CF74078229A")


def _method(obj: ctypes.c_void_p, index: int, restype, *argtypes):
    """Method ``index`` of a COM object's vtable, bound to the object."""
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    fn = proto(vtable[index])
    return lambda *args: fn(obj, *args)


def _check(hr: int, what: str) -> None:
    if hr < 0:
        raise OSError(f"{what} failed (0x{hr & 0xFFFFFFFF:08X})")


class _Endpoint:
    """The default playback device's IAudioEndpointVolume."""

    def __init__(self):
        ole = ctypes.WinDLL("ole32")
        ole.CoInitializeEx.argtypes = (ctypes.c_void_p, wintypes.DWORD)
        ole.CoInitializeEx.restype = ctypes.c_long
        hr = ole.CoInitializeEx(None, 0x2)        # apartment; ok if already
        self._uninit = hr in (0, 1)
        self._ole = ole
        enum = ctypes.c_void_p()
        ole.CoCreateInstance.argtypes = (ctypes.POINTER(_GUID), ctypes.c_void_p, wintypes.DWORD,
                                         ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
        ole.CoCreateInstance.restype = ctypes.c_long
        _check(ole.CoCreateInstance(ctypes.byref(_CLSID_MMDeviceEnumerator), None, _CLSCTX_ALL,
                                    ctypes.byref(_IID_IMMDeviceEnumerator), ctypes.byref(enum)),
               "MMDeviceEnumerator")
        self._objs = [enum]
        device = ctypes.c_void_p()
        get_default = _method(enum, 4, ctypes.c_long, ctypes.c_int, ctypes.c_int,
                              ctypes.POINTER(ctypes.c_void_p))
        _check(get_default(_E_RENDER, _E_CONSOLE, ctypes.byref(device)), "default playback device")
        self._objs.append(device)
        vol = ctypes.c_void_p()
        activate = _method(device, 3, ctypes.c_long, ctypes.POINTER(_GUID), wintypes.DWORD,
                           ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
        _check(activate(ctypes.byref(_IID_IAudioEndpointVolume), _CLSCTX_ALL, None,
                        ctypes.byref(vol)), "endpoint volume")
        self._objs.append(vol)
        self._vol = vol

    def get(self) -> Tuple[int, bool]:
        level = ctypes.c_float()
        _check(_method(self._vol, 9, ctypes.c_long, ctypes.POINTER(ctypes.c_float))(
            ctypes.byref(level)), "GetMasterVolumeLevelScalar")
        muted = wintypes.BOOL()
        _check(_method(self._vol, 15, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(
            ctypes.byref(muted)), "GetMute")
        return round(level.value * 100), bool(muted.value)

    def set_level(self, level: int) -> None:
        level = max(0, min(100, int(level)))
        _check(_method(self._vol, 7, ctypes.c_long, ctypes.c_float, ctypes.c_void_p)(
            level / 100.0, None), "SetMasterVolumeLevelScalar")

    def set_muted(self, muted: bool) -> None:
        _check(_method(self._vol, 14, ctypes.c_long, wintypes.BOOL, ctypes.c_void_p)(
            1 if muted else 0, None), "SetMute")

    def close(self) -> None:
        for obj in reversed(self._objs):
            if obj:
                _method(obj, 2, ctypes.c_ulong)()          # IUnknown::Release
        self._objs = []
        if self._uninit:
            self._ole.CoUninitialize()
            self._uninit = False


def get() -> Tuple[int, bool]:
    """(level 0-100, muted)."""
    e = _Endpoint()
    try:
        return e.get()
    finally:
        e.close()


def press(action: str, step: int = 5) -> Tuple[int, bool]:
    """One press of 'up', 'down' or 'mute'; returns the new (level, muted).
    Up and down unmute first, as on Linux: a press should be heard."""
    e = _Endpoint()
    try:
        level, muted = e.get()
        if action == "mute":
            e.set_muted(not muted)
        else:
            if muted:
                e.set_muted(False)
            e.set_level(level + (step if action == "up" else -step))
        return e.get()
    finally:
        e.close()
