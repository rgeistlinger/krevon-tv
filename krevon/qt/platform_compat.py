"""Cross-platform helpers for the Qt player.

The Qt player was built Linux-first; the Windows port (see
``memory/backlog/windows_player.md``) reuses the same code with a thin
platform-abstraction layer. This module centralizes the handful of
OS-specific decisions — native library names, shared-library extensions,
and GL-backend application attributes — so the rest of ``krevon/qt`` stays
platform-agnostic.

GROUND RULE: **Linux behavior is the established baseline and must stay
identical.** Every helper returns exactly the historical Linux value on
Linux; Windows (and macOS, where relevant) branches are purely additive.
This module runs in production on the Linux players, so a
regression here breaks live TVs.
"""

from __future__ import annotations

import sys

IS_WINDOWS = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

# Shared-library filename extension for this platform. Used to translate the
# libretro core tables (written with the Linux `.so` suffix — the baseline)
# to the right filename per OS.
SHLIB_EXT = ".dll" if IS_WINDOWS else (".dylib" if IS_MAC else ".so")


def sdl_lib_candidates() -> tuple[str, ...]:
    """ctypes filenames to try when loading SDL2, most-specific first.

    Linux returns the exact historical tuple so SDL loading is unchanged.
    """
    if IS_WINDOWS:
        return ("SDL2.dll",)
    if IS_MAC:
        return ("libSDL2-2.0.0.dylib", "libSDL2.dylib")
    return ("libSDL2-2.0.so.0", "libSDL2.so", "libSDL2-2.0.so")


def _swap_shlib_ext(name: str, ext: str) -> str:
    """Replace a trailing ``.so`` with ``ext``; leave anything else alone.

    Pure helper (extension passed in) so the mapping is testable on any OS.
    """
    if name.endswith(".so"):
        return name[: -len(".so")] + ext
    return name


def libretro_core_filename(base_so_name: str) -> str:
    """Map a canonical ``<core>_libretro.so`` name to this platform's file.

    The core tables across the codebase use the Linux ``.so`` suffix. The
    libretro buildbot ships identical basenames per platform with only the
    extension differing (``.dll`` on Windows, ``.dylib`` on macOS), so we
    swap only the extension. On Linux this is a no-op.
    """
    return _swap_shlib_ext(base_so_name, SHLIB_EXT)


def app_temp_dir() -> str:
    """Writable scratch directory for the player's transient state and
    marker files. Linux returns the historical ``/tmp``; Windows has no
    ``/tmp``, so we use a stable per-user run dir under %LOCALAPPDATA%.

    Both the player GUI process and its API-server subprocess call this, so
    they agree on the shared state-file locations by construction.
    """
    import os

    if IS_WINDOWS:
        import tempfile

        base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        d = os.path.join(base, "Krevon", "run")
        os.makedirs(d, exist_ok=True)
        return d
    return "/tmp"


def frozen_data_dir():
    """Per-user WRITABLE root for ``confs/`` + ``runtime/`` when running as a
    FROZEN (PyInstaller) app. Returns ``None`` when not frozen.

    A frozen player has no writable repo root: ``confs/main_config.json`` and
    ``runtime/`` are resolved CWD-relative, and the exe's own dir is typically
    read-only (Program Files / a DMG-style mount). So a double-clicked build
    would fail to persist the first-run config and boot into setup mode every
    launch. When frozen on Windows, return ``%LOCALAPPDATA%\\Krevon`` (created,
    with ``confs/`` + ``runtime/`` subdirs); the caller ``chdir``s there so all
    the existing relative paths land in a per-user writable location, while
    bundled READ-ONLY assets keep resolving via ``__file__``/``_MEIPASS``.

    Returns ``None`` in dev and on the on-device Linux player (not frozen) so
    the CWD stays the repo root exactly as today — byte-for-byte unchanged.
    """
    import os
    import sys

    if not (IS_WINDOWS and getattr(sys, "frozen", False)):
        return None
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    data = os.path.join(base, "Krevon")
    for sub in ("confs", "runtime"):
        try:
            os.makedirs(os.path.join(data, sub), exist_ok=True)
        except OSError:
            pass
    return data


def temp_path(name: str) -> str:
    """A path under :func:`app_temp_dir` for a transient file ``name``.

    On Linux this is ``/tmp/<name>`` — byte-for-byte the historical paths.
    """
    import os

    return os.path.join(app_temp_dir(), name)


def resource_path(*parts: str) -> str:
    """Absolute path to a BUNDLED resource (QML, static web assets, data
    files), correct both from source and from a PyInstaller-frozen build.

    Pass path segments relative to the repo root, e.g.
    ``resource_path("krevon", "qt", "qml", "Player.qml")``.

    From source the base is the repo root (three levels up from this file:
    ``krevon/qt/platform_compat.py`` → repo root), so the result is
    byte-for-byte the historical ``dirname(__file__)``-derived path the
    Linux players use. In a frozen build PyInstaller extracts bundled data
    under ``sys._MEIPASS``; we root there instead so the packaged app finds
    its QML/static/confs. No behavior change unless actually frozen.
    """
    import os
    import sys

    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = sys._MEIPASS  # type: ignore[attr-defined]
    else:
        base = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
    return os.path.join(base, *parts)


def mpv_ipc_path() -> str:
    """The mpv ``input-ipc-server`` endpoint: the player opens it and the API
    server connects to it to drive subtitle/audio/playback routes.

    Linux/macOS use a filesystem socket (unchanged: ``/tmp/mpvsocket``).
    Windows mpv IPC is a NAMED PIPE — ``\\\\.\\pipe\\<name>``, not a file path.
    """
    if IS_WINDOWS:
        return r"\\.\pipe\mpvsocket"
    return "/tmp/mpvsocket"


def libretro_cores_dir() -> str:
    """Per-user directory where Krevon downloads libretro cores.

    Linux returns the historical RetroArch per-user dir unchanged.
    """
    import os

    if IS_WINDOWS:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "RetroArch", "cores")
    if IS_MAC:
        return os.path.expanduser("~/Library/Application Support/RetroArch/cores")
    return os.path.expanduser("~/.config/retroarch/cores")


def add_windows_dll_search_dirs() -> None:
    """Windows: register the dirs holding our bundled native DLLs with the
    loader so bare-name ``ctypes.CDLL`` finds them.

    Python 3.8+ no longer searches ``%PATH%`` (or the cwd) for ctypes DLL
    loads — only the system dirs, the loading module's own dir, and dirs
    registered via ``os.add_dll_directory`` are searched. Our native deps
    (``SDL2.dll`` for libretro input/audio, alongside ``libmpv-2.dll``) live
    next to the interpreter in the dev venv (``…\\Scripts``) or inside the
    PyInstaller bundle when frozen, neither of which ctypes searches by
    default — so a bare ``CDLL("SDL2.dll")`` fails with "Could not find
    module" even though the DLL is right there and loadable by full path.
    Register those dirs once. (libmpv works without this because python-mpv
    resolves its DLL itself; SDL has no such helper.) No-op off Windows.

    Returns nothing; failures are swallowed (a missing dir just means that
    candidate isn't registered — same as before this call existed).
    """
    if not IS_WINDOWS:
        return
    import os
    import sys

    dirs = [os.path.dirname(os.path.abspath(sys.executable))]  # venv Scripts (dev)
    if getattr(sys, "frozen", False):
        mei = getattr(sys, "_MEIPASS", None)
        if mei:
            dirs.append(mei)  # PyInstaller bundle (frozen)
    seen = set()
    for d in dirs:
        if d and d not in seen and os.path.isdir(d):
            seen.add(d)
            try:
                os.add_dll_directory(d)
            except (OSError, AttributeError):
                pass


def libretro_core_search_dirs() -> list[str]:
    """Ordered dirs to search for a libretro core, per platform.

    Linux returns exactly the historical list (env override → system apt
    locations → RetroArch per-user dir). Windows has no system lib dirs, so
    it's the env override + the per-user cores dir.
    """
    import os

    if IS_WINDOWS or IS_MAC:
        dirs = [os.environ.get("KREVON_LIBRETRO_DIR"), libretro_cores_dir()]
    else:
        dirs = [
            os.environ.get("KREVON_LIBRETRO_DIR"),
            "/usr/lib/x86_64-linux-gnu/libretro",
            "/usr/lib/libretro",
            os.path.expanduser("~/.config/retroarch/cores"),
        ]
    return [d for d in dirs if d]


def libretro_buildbot_url() -> str:
    """The libretro nightly buildbot 'latest' base URL for this platform.

    The core basenames are identical across platforms; only this path
    segment and the file extension differ. A Linux ARM box (a Raspberry Pi)
    takes the buildbot's linux/aarch64 builds, which every core Krevon uses
    has: the x86-64 ones it was given could not load there (2026-12-04).
    """
    import platform
    if IS_WINDOWS:
        seg = "windows/x86_64"
    elif IS_MAC:
        seg = "apple/osx/x86_64"
    elif platform.machine().lower() in ("aarch64", "arm64"):
        seg = "linux/aarch64"
    else:
        seg = "linux/x86_64"
    return "https://buildbot.libretro.com/nightly/" + seg + "/latest/"


def acquire_single_instance_lock(name: str):
    """Acquire a process-lifetime single-instance lock named ``name``.

    Returns an opaque object the caller must keep referenced for the process
    lifetime, or ``None`` if another instance already holds the lock. The OS
    auto-releases it on process exit on every platform (no stale PID file).

    Linux: an abstract-namespace Unix datagram socket (the historical
    mechanism — unchanged). Windows Python has no ``socket.AF_UNIX``, so we
    use a session-local named mutex instead.
    """
    if IS_WINDOWS:
        import ctypes

        ERROR_ALREADY_EXISTS = 183
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = k32.CreateMutexW(None, 0, name)
        if not handle:
            return None
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            k32.CloseHandle(handle)
            return None
        return handle

    import socket

    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        s.bind("\0" + name)  # leading NUL = Linux abstract namespace
    except OSError:
        s.close()
        return None
    return s


def configure_stdio_utf8() -> None:
    """Force stdout/stderr to UTF-8 on Windows.

    The codebase logs messages containing non-Latin-1 glyphs (``→`` /
    ``←`` / ``…`` etc.). The Windows console + Python's default stream
    encoding is cp1252, so emitting those raises ``UnicodeEncodeError``
    ("'charmap' codec can't encode") and floods the log with "Logging
    error" tracebacks. Reconfiguring to UTF-8 (with ``errors=replace``)
    fixes it. No-op on Linux/macOS — they're already UTF-8, so behavior
    is unchanged. Best-effort: streams that can't reconfigure are skipped.
    """
    if not IS_WINDOWS:
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            pass


def default_qpa_platform() -> str:
    """Default Qt platform plugin name for ``QT_QPA_PLATFORM``.

    Linux returns the historical ``"xcb"`` (X11 — the test-rig baseline;
    Wayland is a future-day decision). Windows has NO ``xcb`` plugin, so
    forcing it aborts ``QGuiApplication`` construction with a native
    ``qFatal`` ("Could not find the Qt platform plugin xcb", no Python
    traceback). The native Windows plugin is ``"windows"``; macOS is
    ``"cocoa"``. Used with ``os.environ.setdefault`` so an explicit
    operator override is still respected.
    """
    if IS_WINDOWS:
        return "windows"
    if IS_MAC:
        return "cocoa"
    return "xcb"


def qtwebengine_chromium_flags() -> str:
    """Value for ``QTWEBENGINE_CHROMIUM_FLAGS`` (set before QtWebEngine init).

    Linux keeps ``--disable-gpu`` — the established behavior: kiosk web pages
    use CPU rasterization, which dodges Mesa Intel quirks (byte-for-byte the
    historical flag string). **Windows MUST NOT set ``--disable-gpu``:** with
    ``AA_ShareOpenGLContexts`` (required so libmpv + QtWebEngine share a GL
    context), disabling Chromium's GPU prevents it from building that shared
    context → ``Failed to create shared context for virtualization`` and the
    web channels white out. Validated 2026-06-14 on a Windows test PC (Iris Xe):
    dropping ``--disable-gpu`` makes the errors vanish and lets QtWebEngine
    use the real GPU. The autoplay flag (Chromium mirror of Player.qml's
    ``playbackRequiresUserGesture: false``) is kept on all platforms.
    Windows on ARM is the exception and does get ``--disable-gpu`` (below).
    """
    autoplay = "--autoplay-policy=no-user-gesture-required"
    if IS_WINDOWS:
        # Chromium tells Windows it is a media player whenever a page plays
        # sound (the Guide's music), and Windows then puts previous / pause
        # / next and "Guide" in its volume pop-up (2026-11-30: "the whole
        # having pause thing showing when i am just changing is volume is
        # weird"). Krevon's own keys and the remote control playback; the
        # volume keys still change the volume.
        flags = autoplay + " --disable-features=HardwareMediaKeyHandling,MediaSessionService"
        if windows_on_arm():
            # The x64 player runs emulated on Windows on ARM, and Chromium's
            # GPU process there brought the whole player down a moment
            # after start (0xC0000409, 2026-12-05, Windows 11 ARM). With
            # --disable-gpu the pages draw (the Guide, checked on screen);
            # --use-angle=warp kept it up but drew them black.
            flags += " --disable-gpu"
        return flags
    return "--disable-gpu " + autoplay


def windows_on_arm() -> bool:
    """True when Windows itself is ARM64, also when this (x64) process runs
    emulated there, which platform.machine() does not show."""
    if not IS_WINDOWS:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        fn = getattr(k32, "IsWow64Process2", None)
        if fn is None:
            return False
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.USHORT), ctypes.POINTER(wintypes.USHORT)]
        fn.restype = wintypes.BOOL
        process, native = wintypes.USHORT(0), wintypes.USHORT(0)
        if not fn(k32.GetCurrentProcess(), ctypes.byref(process), ctypes.byref(native)):
            return False
        return native.value == 0xAA64          # IMAGE_FILE_MACHINE_ARM64
    except Exception:  # noqa: BLE001 - never stop the player over this
        return False


def apply_gl_platform_attributes() -> None:
    """Set platform-specific Qt GL-backend attributes.

    MUST be called before the QGuiApplication is constructed (and before
    ``QtWebEngineQuick.initialize()``).

    **Windows:** force the desktop OpenGL backend. Qt on Windows defaults to
    the Direct3D RHI and can fall back to ANGLE (GL-over-D3D), but the player
    composites libmpv's render API and QtWebEngine into a *shared OpenGL*
    context, which requires real desktop GL. Validated 2026-06-14 on the
    Windows-on-ARM spike: without ``AA_UseDesktopOpenGL`` the libmpv FBO
    render produced a black window; with it, Qt obtained a desktop GL 4.1
    context and libmpv rendered live frames into the Qt FBO.

    Linux/macOS already use desktop GL, so this is Windows-only — their
    behavior is left untouched.

    BACKEND OVERRIDE (Windows only): ``KREVON_WIN_GL`` selects the GL
    implementation. Default ``"desktop"`` = the validated desktop-OpenGL
    path. ``"angle"`` (aka gles) uses ANGLE = OpenGL-ES-over-Direct3D11 —
    the path Chromium uses natively on Windows, and the one virtualized
    GPUs (e.g. a Parallels VM) support well. Raw desktop-GL *shared*
    context creation fails under such virtual GPUs ("Failed to create
    shared context for virtualization"); ANGLE puts Qt Quick and
    QtWebEngine on the same D3D11-backed driver so the shared context can
    succeed. Keep desktop GL as the default until ANGLE is validated on
    real hardware (the mini PC); the override is the escape hatch for
    weak/virtual GL drivers.
    """
    if not IS_WINDOWS:
        return
    import os
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication

    # Force the Qt Quick scene graph onto the OpenGL RHI backend. Qt6 on
    # Windows defaults the scene graph to Direct3D11, but
    # QQuickFramebufferObject (the MpvItem video layer) is OpenGL-only and
    # silently never renders under D3D11 → mpv's vo=libmpv reports "No render
    # context set" and video is black (web channels still work — QtWebEngine
    # is RHI-agnostic). Validated on a Windows test PC 2026-06-14. No-op on
    # Linux, where the OpenGL RHI is already the default.
    os.environ.setdefault("QSG_RHI_BACKEND", "opengl")

    backend = (os.environ.get("KREVON_WIN_GL") or "desktop").strip().lower()
    if backend in ("angle", "gles", "opengles", "d3d11"):
        QGuiApplication.setAttribute(Qt.AA_UseOpenGLES, True)
    else:
        QGuiApplication.setAttribute(Qt.AA_UseDesktopOpenGL, True)


def assign_to_kill_on_close_job(pid: int):
    """Windows: tie the API-server child to this (parent) process's lifetime.

    The player spawns the FastAPI API server as a separate process. On Linux
    the shutdown net is systemd's ``KillMode=mixed`` (and, failing that, the
    cgroup): the child can never outlive the player. **Windows has no such
    backstop.** If the player is hard-killed (Task Manager, window close,
    ``Stop-Process``) the graceful shutdown handshake never runs and the
    orphaned API child keeps running — squatting on port 7979 and spamming
    the console with health/sync logs (reported 2026-06-14).

    Fix: put the child in a Windows **Job Object** flagged
    ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``. When the last handle to the job
    closes — which the OS does automatically when the parent dies, by ANY
    means — every process in the job is terminated. This is the native
    equivalent of systemd's group kill.

    Returns an opaque job handle the caller MUST keep referenced for the
    player's lifetime (letting it be GC'd/closed early would kill the child
    immediately). Pass it to :func:`close_kill_on_close_job` during graceful
    teardown. Returns ``None`` on non-Windows (no-op) or on any failure —
    the player must not fail to start just because this hardening couldn't be
    applied; worst case is the pre-existing orphan behavior.
    """
    if not IS_WINDOWS:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.SetInformationJobObject.argtypes = (
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        )
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

        _JobObjectExtendedLimitInformation = 9
        _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
        _PROCESS_TERMINATE = 0x0001
        _PROCESS_SET_QUOTA = 0x0100

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            job, _JobObjectExtendedLimitInformation,
            ctypes.byref(info), ctypes.sizeof(info),
        ):
            kernel32.CloseHandle(job)
            return None

        hproc = kernel32.OpenProcess(
            _PROCESS_TERMINATE | _PROCESS_SET_QUOTA, False, int(pid)
        )
        if not hproc:
            kernel32.CloseHandle(job)
            return None
        ok = kernel32.AssignProcessToJobObject(job, hproc)
        kernel32.CloseHandle(hproc)
        if not ok:
            kernel32.CloseHandle(job)
            return None
        return job
    except Exception:
        # Hardening must never break startup. Fall back to the (pre-existing)
        # no-protection behavior on any error.
        return None


def close_kill_on_close_job(job) -> None:
    """Close a job handle from :func:`assign_to_kill_on_close_job`.

    On Windows, if the child is still alive this kills it immediately
    (``KILL_ON_JOB_CLOSE``) rather than waiting for the OS to reap the
    handle at process exit — used in graceful teardown after the child was
    asked to stop. No-op for ``None`` / non-Windows. Best-effort."""
    if not IS_WINDOWS or job is None:
        return
    try:
        import ctypes
        ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(job)
    except Exception:
        pass


class _WindowsConnectionResetFilter:
    """Drops asyncio's report of a connection the other side closed first.

    On Windows, asyncio's Proactor loop logs an ERROR with a traceback
    ("Exception in callback _ProactorBasePipeTransport._call_connection_lost
    … ConnectionResetError: [WinError 10054]") when a client — the on-TV
    web pages, mpv — closes a connection before the server does. Nothing
    is wrong; Linux and macOS say nothing (2026-11-30, the Windows test
    TV's log). Only that record is dropped: any other asyncio message,
    and any other exception, still gets through."""

    def filter(self, record) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError)):
            return "_call_connection_lost" not in record.getMessage()
        return True


def quiet_windows_connection_resets() -> None:
    """Install the filter above on the asyncio logger (Windows only)."""
    if IS_WINDOWS:
        import logging
        logger = logging.getLogger("asyncio")
        if not any(isinstance(f, _WindowsConnectionResetFilter) for f in logger.filters):
            logger.addFilter(_WindowsConnectionResetFilter())


def default_hwdec() -> str:
    """mpv's hwdec when main_config has no player_hwdec: the GPU on
    Windows (auto-safe: nvdec on NVIDIA, d3d11va-copy on AMD, tried
    2026-12-04/05), software elsewhere (Linux: see player_hwdec "direct";
    the Mac player is its own app)."""
    return "auto-safe" if IS_WINDOWS else "no"


def hwdec_in_file(conf_path: str):
    """player_hwdec as written in main_config.json, or None when the file
    has no such key (or can't be read)."""
    import json
    try:
        # utf-8-sig: Notepad saves a BOM (review 2026-12-05).
        with open(conf_path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict) or "player_hwdec" not in data:
        return None
    return str(data.get("player_hwdec") or "")
