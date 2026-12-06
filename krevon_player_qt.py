#!/usr/bin/env python3
"""Krevon Player Qt — Linux Qt 6 player entry point.

Replacement for ``krevon_player.py`` on Linux.

Phase 3 surface (this commit):
  * Spawns the krevon.server API process (same model as krevon_player.py)
  * Spawns a background Tuner thread that owns the channel-tuning
    main loop
  * Tuner reads commands from the API queue + the legacy
    channel.socket file; drives MpvItem via direct method calls
  * Standard scheduled stations (TV / commercials / bumps) play
    end-to-end at parity with krevon_player.py

Out of scope this commit:
  * Music / PPV (later Phase 3 commits)
  * OSD banner (next Phase 3 commit)
  * Web channels (Phase 4)
  * Game channels (Phase 5)
  * Guide channel (Phase 6)
  * Reception filters / scramble effects (deferred polish)

Usage:
    python3 krevon_player_qt.py              # Normal — plays stations
    python3 krevon_player_qt.py path|url     # Phase 2 leftover — one-
                                            # shot playback for testing
"""
from __future__ import annotations

import argparse
import locale
import logging
import logging.handlers
import multiprocessing
import os
import threading
import signal
import sys
import time

# Frozen build (PyInstaller): python-mpv (imported by krevon.qt.mpv_item)
# resolves libmpv-2.dll off %PATH% at import time. PyInstaller bundles the
# DLL but doesn't put the bundle dir on PATH, so `import mpv` would raise
# "Cannot find ... libmpv-2.dll in your system %PATH%". Prepend the bundle
# dir (and the exe dir) here, BEFORE any libmpv import. No-op when running
# from source (sys.frozen unset).
if getattr(sys, "frozen", False):
    _bundle_dir = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    os.environ["PATH"] = (
        _bundle_dir + os.pathsep
        + os.path.dirname(sys.executable) + os.pathsep
        + os.environ.get("PATH", "")
    )
    # Windowed (console=False) frozen builds have sys.stdout/stderr == None.
    # The multiprocessing-spawned API child (and any stray print/logging)
    # would then crash writing to a None stream — and the spawn child
    # re-imports this module, so handle it here at the top. Point stdio at
    # devnull so it's always valid; real logs still go to runtime/krevon.log.
    if sys.stdout is None or sys.stderr is None:
        _devnull = open(os.devnull, "w")
        if sys.stdout is None:
            sys.stdout = _devnull
        if sys.stderr is None:
            sys.stderr = _devnull
# This is the TV app: a TV not set up yet listens on the players' port
# (krevon/listen_port.py), and its API process inherits the mark.
os.environ.setdefault("KREVON_PROCESS", "player")

# Linux: look a name up one question at a time. glibc asks a DNS server for
# the IPv4 and IPv6 addresses at once; some servers (home routers, the
# Parallels VM network) drop one of the two answers, and glibc waits 5 s
# before asking again. mpv opens every file anew, so each channel change
# waited 5 s on a remote server's name before a picture: 5.07 s → 0.03 s
# with this (Raspberry Pi VM, 2026-12-04). glibc reads it when its resolver
# starts, so it has to be set before anything in this process looks a name
# up; libmpv runs in this process, and the API process inherits it.
if sys.platform.startswith("linux"):
    os.environ.setdefault("RES_OPTIONS", "single-request-reopen")

# Locale must be 'C' before any libmpv call. Qt6 resets locale on
# QApplication construction, so we set it AGAIN after that.
locale.setlocale(locale.LC_NUMERIC, "C")

# Module-level logger: helpers above main() (e.g. _maybe_get_loudness_af)
# log from their failure paths, which can run before main()'s local logger
# exists — referencing a main()-local here was a boot-time NameError crash
# loop when the master was unreachable at startup.
log = logging.getLogger("Krevon.player")

# Default the Qt platform plugin per-OS: X11 ("xcb") on the Linux test
# rig (Wayland is a future-day decision), the native plugin elsewhere.
# Forcing "xcb" on Windows aborts QGuiApplication ("Could not find the
# Qt platform plugin xcb") — see krevon/qt/platform_compat. setdefault
# so an explicit operator QT_QPA_PLATFORM override still wins.
from krevon.qt.platform_compat import default_qpa_platform
os.environ.setdefault("QT_QPA_PLATFORM", default_qpa_platform())

# player_hwdec "direct" (Linux): the GPU decodes and the picture stays on it
# — Qt on EGL, Chromium on ANGLE over EGL, libmpv given the display. Why and
# what was measured: krevon/qt/direct_decoding.py. Decided here, before Qt
# and QtWebEngine start; a start after one that died early runs without it.
_HWDEC_DIRECT = False
_HWDEC_DIRECT_SKIPPED = ""
if sys.platform.startswith("linux") and os.environ.get("QT_QPA_PLATFORM") == "xcb":
    from krevon.qt import direct_decoding as _dd
    _dd_root = os.path.dirname(os.path.abspath(__file__))
    if _dd.setting(os.path.join(_dd_root, "confs", "main_config.json")) == _dd.DIRECT:
        try:
            from krevon.build_id import current_build as _cb
            _dd_build = _cb()
        except Exception:  # noqa: BLE001
            _dd_build = None
        _dd_ok, _HWDEC_DIRECT_SKIPPED = _dd.start_allowed(_dd_root, _dd_build)
        if _dd_ok:
            os.environ.setdefault("QT_XCB_GL_INTEGRATION", "xcb_egl")
            os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = _dd.chromium_flags(
                os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS"))
            _HWDEC_DIRECT = True

# QtWebEngine Chromium flags — set BEFORE any QtWebEngine import so
# Chromium's renderer subprocess picks them up. Mirrors the systemd
# config that's been running on a Linux player install for months
# (verified 2026-04-27 by reading /proc/<pid>/environ on a live
# player box).
#
# --disable-gpu (LINUX/macOS ONLY): kiosk web pages don't need GPU
# acceleration; CPU rasterization is fast enough and avoids any future
# Mesa Intel rendering quirks (the original rig text-shadow ghost
# regression that turned out to be PySide 6.8's bundled Chromium and was
# fixed by upgrading to PySide6 6.11; --disable-gpu was a defensive parity
# move with the first Linux player that survives the cleanup). NOT set on
# Windows: with AA_ShareOpenGLContexts it stops Chromium building the
# shared GL context → "Failed to create shared context for virtualization"
# + white web channels (a Windows test PC with Iris Xe, 2026-06-14). See
# platform_compat.
#
# --autoplay-policy=no-user-gesture-required: Chromium-side mirror
# of Player.qml's `settings.playbackRequiresUserGesture: false`
# (kiosk webview never gets a user gesture, so audio.play()
# would otherwise reject).
#
# Only affects QtWebEngine's renderer subprocess — libmpv's
# MPVRenderContext keeps its own hardware-accelerated GL context.
from krevon.qt.platform_compat import qtwebengine_chromium_flags
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", qtwebengine_chromium_flags())

from PySide6.QtCore import QTimer, QUrl, QObject, Qt
from PySide6.QtGui import QColor, QGuiApplication, QSurfaceFormat
from PySide6.QtQml import qmlRegisterType
from PySide6.QtQuick import QQuickView
from krevon.qt.platform_compat import apply_gl_platform_attributes, temp_path

# Heavy GUI-process graphics bring-up — GL context sharing, the Windows GL
# backend, QtWebEngine (Chromium) init, and the libmpv/libretro native
# loads. SKIP all of it when this module is re-imported by a multiprocessing
# SPAWN child: on Windows the API-server subprocess is spawned (not forked),
# which re-imports this module under __name__ == "__mp_main__" to bootstrap
# the child. Re-running QtWebEngine + libmpv init there is pure waste — the
# API child only serves FastAPI and never builds the QML scene. On Linux the
# API server is FORKED (no re-import), so "__mp_main__" never occurs and this
# block runs exactly as before — Linux behavior is byte-for-byte unchanged.
# (MpvItem/LibretroItem/QtWebEngineQuick are referenced only inside main(),
# which the spawn child never calls.)
if __name__ != "__mp_main__":
    # AA_ShareOpenGLContexts MUST be set BEFORE QtWebEngineQuick.initialize()
    # — required by QtWebEngine when sharing a window with other GL-using
    # items (the libmpv MPVRenderContext rendering into MpvItem). Without it
    # QtWebEngine takes ownership of the GL context and the MpvRenderContext
    # can no longer paint — the entire QQuickWindow goes black even for
    # non-web channels (music audible, screen black). Documented at
    # https://doc.qt.io/qt-6/qtwebengine-platform-notes.html
    QGuiApplication.setAttribute(Qt.AA_ShareOpenGLContexts, True)
    # Windows: force the GL backend BEFORE QtWebEngine init (Qt-on-Windows
    # defaults to D3D/ANGLE; the libmpv render API + QtWebEngine share an
    # OpenGL context; validated on the 2026-06-14 WoA spike). No-op on
    # Linux/macOS. See krevon/qt/platform_compat.
    apply_gl_platform_attributes()
    # QtWebEngineQuick MUST be imported AND initialize()'d BEFORE the
    # QGuiApplication is constructed (in main()).
    from PySide6.QtWebEngineQuick import QtWebEngineQuick
    QtWebEngineQuick.initialize()

    from krevon.qt.mpv_item import MpvItem
    from krevon.qt.libretro_item import LibretroItem


def _setup_surface_format() -> None:
    """Request an OpenGL surface BEFORE QApplication.

    NOTE: do NOT request a Core profile explicitly. Mesa Intel
    ADL-N (the test box's GPU) replies "OpenGL Core Profile was
    requested, but it is not supported on the current platform.
    Falling back to a non-Core profile" and on top of that the
    fallback path can SIGTRAP at QtWebEngine init under some
    driver versions. Compatibility profile is fine for both
    libmpv render API and QtWebEngine.
    """
    fmt = QSurfaceFormat()
    fmt.setRenderableType(QSurfaceFormat.OpenGL)
    fmt.setMajorVersion(3)
    fmt.setMinorVersion(3)
    # Compatibility profile (default) instead of Core — works
    # everywhere libmpv works; doesn't hit the Mesa fallback path.
    fmt.setSwapInterval(1)
    QSurfaceFormat.setDefaultFormat(fmt)


def _generate_setup_qr_png(url: str, out_path: str | None = None) -> str | None:
    """Best-effort QR PNG generator for the first-run setup overlay.
    Returns the path on success, None on any failure (qrcode lib not
    installed, write failure, etc). Caller passes path into the QML
    setupOverlay; absent path → overlay falls back to URL-only display.
    """
    if out_path is None:
        out_path = temp_path("krevon-setup-qr.png")
    try:
        import qrcode  # type: ignore
    except ImportError:
        logging.getLogger("Krevon.player").info(
            "qrcode lib not installed — setup overlay will show URL only "
            "(install with: pip install qrcode[pil])"
        )
        return None
    try:
        # Box size 10 + border 2 produces ~290px square at the v=4 size
        # this URL fits in. Plenty crisp on a 4K TV at width 0.36 of
        # screen height.
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=2,
        )
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="white", back_color="#0b0d12")
        img.save(out_path)
        return out_path
    except Exception as e:
        logging.getLogger("Krevon.player").warning(
            "setup QR generation failed: %s — overlay will show URL only", e,
        )
        return None


def _detect_local_setup_url(port: int = 7979) -> str:
    """Best-effort URL the user types into their phone. Tries to
    resolve a non-loopback hostname; falls back to the machine's
    short hostname if no IP-based answer is reachable."""
    import socket as _socket
    try:
        # Connect-without-sending trick to discover the route's source IP.
        s = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 53))
        ip = s.getsockname()[0]
        s.close()
        return f"http://{ip}:{port}/static/setup.html"
    except Exception:
        host = _socket.gethostname() or "localhost"
        return f"http://{host}:{port}/static/setup.html"


class _SkipMonitor(Exception):
    """Sentinel to bail out of the master-monitor wiring block when
    we're in setup mode. Caught by the surrounding try/except Exception
    so the player keeps booting without trying to reach a master that
    isn't configured yet."""
    pass


def _resolve_qml_path() -> str:
    # resource_path resolves bundled assets correctly both from source (==
    # the historical repo-root path the Linux players use) and from a frozen
    # PyInstaller build (under sys._MEIPASS). See krevon/qt/platform_compat.
    from krevon.qt.platform_compat import resource_path
    return resource_path("krevon", "qt", "qml", "Player.qml")


def _log_window_lifecycle(app, view) -> None:
    """Say in the log why the player is closing when nobody asked it to
    (2026-12-03: the Windows player quit twice in an evening, untouched,
    with only "Qt event loop exited" in its log; once right after the PC
    woke from sleep). Every deliberate quit already logs its reason; this
    covers the window being closed or losing its screen, and Qt's own
    messages, which a Windows GUI app with no console otherwise loses."""
    from PySide6.QtCore import QtMsgType, qInstallMessageHandler

    qt_log = logging.getLogger("Krevon.qt.messages")

    def _qt_message(kind, context, message):
        # Qt is chatty: its warnings go in at info, so a harmless one
        # never counts as a warning in Krevon's log; critical and fatal
        # stay warnings.
        level = (logging.WARNING if kind in (QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg)
                 else logging.INFO if kind == QtMsgType.QtWarningMsg else logging.DEBUG)
        qt_log.log(level, "Qt: %s", message)

    hooks = [
        (lambda: qInstallMessageHandler(_qt_message)),
        (lambda: app.lastWindowClosed.connect(lambda: log.info("the player's window was closed"))),
        (lambda: app.aboutToQuit.connect(lambda: log.info("Qt is about to quit"))),
        (lambda: app.screenAdded.connect(lambda s: log.info("screen added: %s", s.name()))),
        (lambda: app.screenRemoved.connect(lambda s: log.info("screen removed: %s", s.name()))),
        (lambda: view.visibilityChanged.connect(
            lambda v: log.info("window visibility: %s", getattr(v, "name", v)))),
        (lambda: view.closing.connect(
            lambda _event: log.info("window closing (asked by the system or a key)"))),
    ]
    for hook in hooks:
        try:
            hook()
        except Exception as e:  # noqa: BLE001 — diagnostics never stop the player
            log.info("window lifecycle logging not set up: %s", e)


def _maybe_get_media_secret() -> str | None:
    try:
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf or {}
    except Exception:
        return None
    if not (conf.get("master_url") or "").strip():
        return None
    secret = (conf.get("cached_media_secret") or "").strip()
    if secret:
        return secret
    # Fallback: cross-process source of truth. The file is
    # `<master_url>\n<secret>` — _load_cached parses it correctly;
    # the previous naive fp.read().strip() returned "url\nsecret"
    # as the "secret" (a latent auth-fail if this path ever hit).
    try:
        from krevon.media_secret_refresh import _load_cached
        return (_load_cached()[1] or "").strip() or None
    except Exception:  # noqa: BLE001
        return None


def _maybe_get_loudness_af() -> str | None:
    """Fetch the house-wide loudness-leveling config from master and
    build the libmpv `af` string. Returns None when loudness is
    disabled or master is unreachable — the player then plays
    unfiltered, which is the safe default. Mirrors the broadcaster's
    browser-channel loudnorm so the TVs match the rest of the house.

    Uses the plain `requests` session, which the CF-Access player
    install monkeypatches to attach the service token for master-host
    requests — so this works for both direct-IP boxes and
    tunnel-routed boxes."""
    try:
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf or {}
    except Exception:
        return None
    master_url = (conf.get("master_url") or "").strip()
    if not master_url:
        return None
    try:
        import requests
        r = requests.get(master_url.rstrip("/") + "/player/audio-config",
                         timeout=8)
        r.raise_for_status()
        data = r.json() or {}
    except Exception as e:  # noqa: BLE001
        log.warning("loudness config fetch failed (%s); playing unfiltered", e)
        return None
    if not bool(data.get("loudness_enabled", True)):
        log.info("loudness leveling disabled house-wide; playing unfiltered")
        return None
    # Master sends the finished filter (krevon/audio_leveling.py) so the
    # house can change how it levels without touching the players.
    af = data.get("af")
    if isinstance(af, str) and af.strip():
        return af.strip()
    try:
        target = int(data.get("loudness_target_lufs", -24))
    except (TypeError, ValueError):
        target = -24
    return f"loudnorm=I={target}:TP=-1.5:LRA=11"


def _start_api_server_with_shutdown_queue(shutdown_queue, command_q,
                                          input_cmd_q, log_q=None):
    """Run the FastAPI server in this process. Mirrors
    krevon_player.py:start_api_server_with_shutdown_queue exactly so
    the API behavior is identical between the legacy and Qt
    players. ``input_cmd_q`` is the controller-calibration command
    forwarding queue — see krevon/qt/libretro_input.py. ``log_q``
    carries this process's log records to the player's log file when
    this process did not inherit it (see _log_through_player)."""
    _log_through_player(log_q)
    from krevon.qt.platform_compat import quiet_windows_connection_resets
    quiet_windows_connection_resets()
    # Cloudflare Access: re-install the service-token injection in THIS
    # process. On Windows the API server is multiprocessing-SPAWNED (a fresh
    # interpreter that re-imports krevon clean), so the monkeypatch installed
    # in main() does NOT carry over — and every request this process makes to
    # the master (sync-from-master's db/dump + confs pulls, the _master_proxy)
    # would go out WITHOUT the CF-Access headers → 403 at the edge. Python
    # 3.14 starts it fresh on Linux too (forkserver, not fork; Ubuntu 26.04),
    # so the call matters there as well. On a forked child it is a no-op
    # (the _INSTALLED guard short-circuits), as it is when there's no
    # runtime/cf_access.json token file. Mirrors the
    # installs in main() and headless_server.py.
    try:
        from krevon import cf_access
        from krevon.station_manager import StationManager
        cf_access.install_for_player(
            (StationManager().server_conf.get("master_url") or "").strip()
        )
    except Exception as e:  # noqa: BLE001
        logging.getLogger("Krevon.cf_access").warning(
            "cf_access install (api-child) failed: %s", e
        )

    # Linux: die with the parent. This child is forked from the player
    # and INHERITS the player's abstract single-instance lock socket AND
    # binds :7979. If the player exits abruptly (Alt-F4, crash, kill)
    # before it can drain us via the shutdown queue, an orphaned child
    # keeps BOTH the lock and the port — so the next launch fails the
    # single-instance check / can't bind :7979 ("spinner then nothing",
    # needing a manual `fuser -k 7979/tcp`). PR_SET_PDEATHSIG makes the
    # kernel SIGKILL us the moment the parent dies, freeing both. This is
    # the Linux equivalent of the Windows kill-on-close Job Object. No-op
    # off Linux.
    try:
        import sys as _sys
        if _sys.platform.startswith("linux"):
            import ctypes as _ctypes
            import signal as _signal
            _ctypes.CDLL("libc.so.6", use_errno=True).prctl(
                1, _signal.SIGKILL)  # PR_SET_PDEATHSIG = 1
    except Exception:
        pass
    from krevon.server import server
    server.run_with_shutdown_queue(
        shutdown_queue, command_q, input_cmd_queue=input_cmd_q,
    )


def _log_through_player(log_q) -> None:
    """A forked API server (Linux) inherits the player's log handlers; a
    spawned one (Windows) starts with none, and everything it logged —
    sync, pairing, the server's own warnings — was lost (2026-11-29). It
    then hands its records to the player through ``log_q``, and the
    player writes them to runtime/krevon.log with its own (see
    _start_log_listener). One writer, so rotation keeps working."""
    root = logging.getLogger()
    if log_q is None or root.handlers:
        return
    from logging.handlers import QueueHandler
    root.addHandler(QueueHandler(log_q))
    root.setLevel(logging.INFO)


def _start_log_listener(log_q):
    """Write records the API server sends through ``log_q`` with the
    player's own handlers. Returns the listener (stop it at exit)."""
    from logging.handlers import QueueListener
    listener = QueueListener(log_q, *logging.getLogger().handlers,
                             respect_handler_level=True)
    listener.start()
    return listener


def _setup_file_logging():
    """Stream INFO+ to runtime/krevon.log with rotation. Matches the
    legacy krevon_player.py log setup so /system/logs.html keeps
    working."""
    log_file_path = "runtime/krevon.log"
    try:
        os.makedirs(os.path.dirname(log_file_path) or ".", exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            log_file_path, maxBytes=5 * 1024 * 1024, backupCount=5,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter(
            "%(asctime)s:%(levelname)s:%(name)s:%(message)s"
        ))
        logging.getLogger().addHandler(handler)
    except OSError as e:
        logging.getLogger("Krevon.player").warning(
            "Failed to set up rotating log %s: %s", log_file_path, e,
        )


def main() -> int:
    # Windows keep-running check (krevon/qt/keep_running.py): the task runs
    # this once a minute; it leaves at once, before Qt and the log, unless
    # the player is wanted and not running.
    if "--keep-running" in sys.argv:
        from krevon.qt import keep_running
        if not keep_running.should_start():
            return 0
        sys.argv.remove("--keep-running")
    # Windows: stdout/stderr default to cp1252 → log lines with arrows
    # ("→") etc. raise UnicodeEncodeError. Force UTF-8 before any logging
    # is configured. No-op on Linux/macOS. See krevon/qt/platform_compat.
    from krevon.qt.platform_compat import (
        configure_stdio_utf8, add_windows_dll_search_dirs,
    )
    configure_stdio_utf8()
    # Windows: register the native-DLL dirs (venv Scripts / frozen bundle) so
    # bare-name ctypes.CDLL("SDL2.dll") for libretro input/audio resolves —
    # Python 3.8+ no longer searches %PATH%. No-op on Linux/macOS.
    add_windows_dll_search_dirs()
    # Windows: SDL must poll the gamepad on its OWN pumped thread or button
    # state never updates from a headless thread (pad enumerates but reads 0
    # presses; verified on a Windows test PC). The SDL_HINT_JOYSTICK_THREAD
    # must be set before the FIRST SDL_Init anywhere in the process — set it
    # via env here so it covers BOTH the input and audio SDL inits regardless
    # of order. No-op off Windows.
    if sys.platform.startswith("win"):
        # SDL needs a Win32 message pump for gamepad device + input events;
        # the headless player thread has none, so the pad enumerates stale and
        # reads 0. Force the XInput backend (RAWINPUT=0): it POLLS the
        # controller slots directly — no message pump needed for detection OR
        # input — plus give SDL its own joystick thread. Verified on a
        # Windows test PC.
        os.environ["SDL_JOYSTICK_THREAD"] = "1"
        os.environ["SDL_JOYSTICK_RAWINPUT"] = "0"
    # Frozen builds have no writable repo root — confs/ + runtime/ are
    # CWD-relative. Relocate the CWD to a per-user writable dir so a
    # double-clicked exe persists its config (otherwise it re-runs first-run
    # setup every launch). MUST run before logging (the log file lives under
    # runtime/) and before the API child spawns (it inherits this CWD). No-op
    # in dev / on the Linux player (not frozen). See platform_compat.
    from krevon.qt.platform_compat import frozen_data_dir
    _frozen_data_dir = frozen_data_dir()
    if _frozen_data_dir:
        os.chdir(_frozen_data_dir)
    logging.basicConfig(
        format="%(asctime)s %(levelname)s:%(name)s:%(message)s",
        level=logging.INFO,
    )
    _setup_file_logging()
    log = logging.getLogger("Krevon.player")
    if _frozen_data_dir:
        log.info("frozen build: per-user data/config dir = %s", _frozen_data_dir)

    parser = argparse.ArgumentParser(description="Krevon Player Qt")
    parser.add_argument(
        "--play-once", default=None,
        help="Phase 2 holdover: play a single media file/URL and exit",
    )
    parser.add_argument(
        "--no-fullscreen", action="store_true",
        help="Show as a regular window (debug aid)",
    )
    parser.add_argument(
        "--no-remote", action="store_true",
        help="Windows: don't auto-start the in-process remote bridge",
    )
    parser.add_argument(
        "--no-api", action="store_true",
        help="Skip spawning the krevon.server API process (debug aid)",
    )
    args = parser.parse_args()

    # A crash in native code leaves every thread's Python stack in the
    # journal (or the terminal). Not on Windows: there faulthandler reports
    # every Windows exception, also the ones libmpv's LuaJIT raises and
    # handles itself while mpv starts, and dumps all threads' stacks while
    # they run — the Windows player crashed at start in python312.dll at
    # random places (2026-11-29). A Windows build has no console to dump to
    # anyway.
    import faulthandler
    if sys.platform != "win32":
        try:
            faulthandler.enable(all_threads=True)
        except Exception:  # noqa: BLE001 — no usable stderr; nothing to dump to
            pass

    # ----- Hang watchdog (systemd) -----
    # Read $NOTIFY_SOCKET now and take it out of the environment, BEFORE
    # the API server is forked: the socket is for this process only. The
    # pings themselves start with the Qt event loop, further down. Started
    # by hand (no socket) this is a no-op. See krevon/sd_notify.py.
    from krevon import sd_notify
    service_notifier = sd_notify.Notifier.from_environment()
    _watchdog_fired_at = sd_notify.take_watchdog_marker(
        sd_notify.watchdog_marker_path(
            os.path.dirname(os.path.abspath(__file__))))
    if _watchdog_fired_at is not None:
        log.warning(
            "The previous run was stopped by the hang watchdog at %s: the "
            "player had stopped responding (frozen picture), so systemd "
            "restarted it. `journalctl --user -u krevon` has where it was "
            "stuck.",
            time.strftime("%Y-%m-%d %H:%M:%S",
                          time.localtime(_watchdog_fired_at)),
        )

    # Tested on X11 desktops only; say so once if this is something else.
    from krevon.desktop_session import untested_session_note
    _session_note = untested_session_note(os.environ)
    if _session_note:
        log.info(_session_note)

    # ----- Single-instance guard -----
    # Prevent multiple krevon_player_qt processes from stacking.
    # Multi-instance bites hard because each has its own QML window
    # and its own Tuner thread reading the channel.socket file
    # (which truncates after read) — channel-change commands land
    # on whichever Tuner reads first, often NOT the visible one,
    # so the user sees their commands ignored.
    # Cross-platform: Linux uses an abstract Unix socket (unchanged),
    # Windows a named mutex (no AF_UNIX there). See krevon/qt/platform_compat.
    from krevon.qt.platform_compat import acquire_single_instance_lock
    _instance_lock = acquire_single_instance_lock("krevon-player-qt.lock")
    if _instance_lock is None:
        # The TV is already on: on Windows Launch at login and the Keep
        # Running task both start it at sign-in, so a second start is
        # routine, not an error (release review 2026-12-04).
        log.info(
            "the player is already running; this start does nothing. "
            "(Linux reset: `fuser -k 7979/tcp; pkill -9 -f krevon_player_qt; "
            "pkill -9 -f QtWebEngineProcess`; Windows: close the other one.)"
        )
        return 4
    # Hold the reference so it isn't GC'd for the process lifetime.
    globals()["_KEEPALIVE_INSTANCE_LOCK"] = _instance_lock
    if sys.platform == "win32":
        # On until its user closes it (krevon/qt/keep_running.py).
        from krevon.qt import keep_running as _keep_running
        _keep_running.wanted_on()

    # ----- First-run setup mode gate -----
    # If confs/main_config.json is missing or lacks the setup_complete
    # marker, boot in setup mode: skip the tuner + master health
    # monitor so we don't burn cycles trying to reach a master that
    # isn't configured yet. The API server (spawned below) will gate
    # itself to expose only the setup endpoints + the wizard page.
    # Phase 3 of First-Run Wizard project, 2026-04-28.
    from krevon import setup_state
    is_setup_mode = setup_state.is_setup_required()
    if is_setup_mode:
        # Materialize the token so it's printed to log + stdout where
        # the QML wizard / a sysadmin shell user can find it.
        setup_state.current_token()
        # INFO: a new install starting in setup mode is the expected
        # first start, not something wrong.
        from krevon import listen_port
        log.info(
            "Krevon SETUP MODE active — tuner disabled. "
            "Visit http://<host>:%s/static/setup.html to configure.",
            listen_port.port())

    # ----- Bring up StationManager + sync media-access secret -----
    from krevon.station_manager import StationManager
    manager = StationManager()
    is_player = manager.server_conf.get("role") == "player"

    # Cloudflare Access: attach service-token headers to every request this
    # player makes to the master (over the public tunnel). Must run BEFORE
    # the first master request (the credentials pull just below). No-op
    # unless a runtime/cf_access.json token file is present.
    if is_player:
        try:
            from krevon import cf_access
            cf_access.install_for_player(
                (manager.server_conf.get("master_url") or "").strip())
        except Exception as e:
            log.warning("cf_access install (player) failed: %s", e)

    if is_player:
        try:
            from krevon.media_secret_refresh import refresh_into_server_conf
            refresh_into_server_conf(manager.server_conf)
        except Exception as e:
            log.warning("media_secret refresh failed (non-fatal): %s", e)

    # ----- Spawn the API server process -----
    api_proc = None
    api_job = None  # Windows Job Object handle tying the API child to us
    api_commands_queue = None
    shutdown_queue = None
    input_cmd_queue = None
    log_listener = None
    # This boot's webview token: the API server (a child process, which
    # inherits it through the environment) trusts the on-TV webview by it.
    # Must exist before the server is spawned.
    from krevon import request_trust
    request_trust.new_webview_token()
    if not args.no_api:
        shutdown_queue = multiprocessing.Queue()
        api_commands_queue = multiprocessing.Queue()
        # Calibration / mapping commands flow API process → player
        # process via this queue. Player drains it on every input
        # pump tick. State READS go the other direction via a
        # /tmp/krevon-input-state.json file the player publishes.
        # See krevon/qt/libretro_input.py for the full bridge.
        input_cmd_queue = multiprocessing.Queue()
        log_queue = multiprocessing.Queue()
        log_listener = _start_log_listener(log_queue)
        api_proc = multiprocessing.Process(
            target=_start_api_server_with_shutdown_queue,
            args=(shutdown_queue, api_commands_queue, input_cmd_queue,
                  log_queue),
        )
        api_proc.start()
        log.info("API server process started (pid=%s)", api_proc.pid)
        # Windows-only: tie the API child to this process's lifetime via a
        # Job Object (KILL_ON_JOB_CLOSE). On Linux the systemd cgroup is the
        # shutdown net; Windows has none, so a hard-killed player would
        # orphan the child (squatting on :7979, spamming health/sync logs).
        # Keep `api_job` referenced for the whole run — see teardown. No-op
        # / None on Linux.
        from krevon.qt.platform_compat import assign_to_kill_on_close_job
        api_job = assign_to_kill_on_close_job(api_proc.pid)
        if api_job is not None:
            log.info("API child bound to Windows kill-on-close Job Object")

    # When the hang watchdog fires, systemd first sends SIGUSR2 (the
    # drop-in's WatchdogSignal=) and kills the unit a few seconds later.
    # Answer it with every thread's Python stack in the journal — where
    # the GUI thread was stuck is the first thing anyone will ask — and
    # carry on: no core file. faulthandler's handler is C code, so it runs
    # even while the GUI thread is stuck. Only under systemd's socket (a
    # player started by hand keeps SIGUSR2's ordinary meaning), and only
    # after the API server was forked, so that one does not inherit it.
    if service_notifier.enabled:
        try:
            faulthandler.register(signal.SIGUSR2, all_threads=True,
                                  chain=False)
        except Exception as e:  # noqa: BLE001
            log.info("no stack dump on a watchdog stop (%s)", e)

    # ----- Qt setup -----
    _setup_surface_format()
    app = QGuiApplication(sys.argv)
    locale.setlocale(locale.LC_NUMERIC, "C")  # Qt resets it; reassert.

    # WebEngine user-agent override. Some external pages (notably
    # weather.com/retro) UA-sniff aggressively and serve a heavily
    # styled "retro" CSS with multi-layer text-shadow when they
    # detect Chromium. That CSS renders cleanly under WebKit
    # (Safari, Mac player) but produces visible character-doubling
    # ghosts under QtWebEngine on Linux — same artifact whether the
    # WebEngineView is mounted via QtWebEngineQuick (this player) or
    # QtWebEngineWidgets (the legacy webrender subprocess), so it is
    # NOT a Quick-vs-Widgets rendering difference. The legacy
    # webrender's fix was setting a non-browser UA
    # ("Krevon-WebRender/1.0", see krevon/webrender/web_render.py:22)
    # which causes weather.com to serve a much simpler page that
    # doesn't trip QtWebEngine's text-shadow rendering. We mirror
    # that exact UA so behavior on this player matches what the
    # legacy player showed on the same TV. The UA also carries
    # this boot's webview token (request_trust) after that prefix.
    try:
        from PySide6.QtWebEngineCore import QWebEngineProfile
        QWebEngineProfile.defaultProfile().setHttpUserAgent(
            request_trust.webview_user_agent()
        )
        log.info("WebEngine httpUserAgent set to Krevon-WebRender/1.0 (+ boot token)")
    except Exception as e:
        log.warning("WebEngine httpUserAgent set raised: %s", e)

    qmlRegisterType(MpvItem, "Krevon", 1, 0, "MpvItem")
    qmlRegisterType(LibretroItem, "Krevon", 1, 0, "LibretroItem")

    view = QQuickView()
    view.setResizeMode(QQuickView.SizeRootObjectToView)
    view.setTitle("Krevon")

    # Adult-PIN-gate bridge — QML-facing QObject for the on-screen
    # PIN overlay. Lives on the GUI thread; polls the (thread-safe)
    # AdultPinGate singleton + emits property-change signals so QML
    # can bind to gate state. Has to be set as a context property
    # BEFORE setSource() so the QML overlay's `adultBridge.*`
    # references resolve at first render.
    try:
        from krevon.qt.adult_bridge import AdultPinBridge
        adult_bridge = AdultPinBridge()
        view.rootContext().setContextProperty("adultBridge", adult_bridge)
        log.info("AdultPinBridge ready — QML overlay will bind to gate state")
    except Exception as e:
        log.warning("AdultPinBridge init failed (PIN overlay disabled): %s", e)
        adult_bridge = None

    # In-app overlay bridge — QML-facing QObject that polls
    # /player/overlay/state every 250ms and exposes properties
    # the transport / volume / CC overlay items bind to.
    try:
        from krevon.qt.overlay_bridge import OverlayBridge
        # Pass the CONFIGURED port — the bare default left every
        # overlay (transport/volume/CC/info/weather/MV strap) silently
        # dead on a box running on a non-default port.
        try:
            from krevon import listen_port as _lp_ob
            from krevon.station_manager import StationManager as _SM_ob
            _ob_port = _lp_ob.port(_SM_ob().server_conf)
        except Exception:
            _ob_port = 7978
        overlay_bridge = OverlayBridge(server_port=_ob_port)
        view.rootContext().setContextProperty("overlayBridge", overlay_bridge)
        log.info("OverlayBridge ready — QML overlays will bind to state")
    except Exception as e:
        log.warning("OverlayBridge init failed (overlays disabled): %s", e)
        overlay_bridge = None

    # On-TV Settings overlay bridge — polls SettingsState (flipped by
    # the /player/settings/* routes off the Sofabaton Menu key) and
    # exposes `settingsBridge.*` for the QML SettingsOverlay. Linux
    # parity for the Mac on-TV settings; see
    # backlog/linux_on_tv_settings.md.
    try:
        from krevon.qt.settings_bridge import SettingsBridge
        settings_bridge = SettingsBridge()
        view.rootContext().setContextProperty("settingsBridge", settings_bridge)
        log.info("SettingsBridge ready — QML on-TV settings overlay armed")
    except Exception as e:
        log.warning("SettingsBridge init failed (on-TV settings disabled): %s", e)
        settings_bridge = None

    # Channel-change black-flash bridge — exposed to QML so the
    # WebEngineView's onLoadingChanged can call clear_on_first_frame()
    # when a web channel finishes loading. Mac-player parity, see
    # krevon/qt/transition_bridge.py for the threading + safety-
    # timer design notes.
    try:
        from krevon.qt.transition_bridge import TransitionBridge
        transition_bridge = TransitionBridge()
        view.rootContext().setContextProperty("transitionBridge", transition_bridge)
        log.info("TransitionBridge ready — channel-change black-flash armed")
    except Exception as e:
        log.warning("TransitionBridge init failed (no black-flash): %s", e)
        transition_bridge = None

    qml_path = _resolve_qml_path()
    log.info("Loading QML scene: %s", qml_path)
    view.setSource(QUrl.fromLocalFile(qml_path))
    if view.status() != QQuickView.Ready:
        for err in view.errors():
            log.error("QML error: %s", err.toString())
        return 2
    _log_window_lifecycle(app, view)

    if args.no_fullscreen:
        view.resize(1280, 720)
        view.show()
    elif sys.platform.startswith(("win", "linux")):
        # Windows and Linux (2026-12-04): full screen at once, on black. (Shown at the default
        # size first and made full screen later, the part not yet drawn
        # showed as a white box for seconds, 2026-11-29.) DesktopControls
        # (below, once the scene is up) owns the pointer from here: hidden
        # while the mouse is still, shown with Window / Quit buttons when
        # it moves.
        view.setColor(QColor("black"))
        # Invisible until its first frame is drawn: Windows shows a new
        # OpenGL window white until then (a second on the test MacBook,
        # 2026-11-29).
        view.setOpacity(0.0)
        from krevon.qt.desktop_controls import load_window_state
        _win_state = load_window_state()
        if _win_state["full_screen"]:
            view.showFullScreen()
        else:
            if _win_state["geometry"]:
                view.setGeometry(*_win_state["geometry"])
            else:
                view.resize(1280, 720)
            view.show()
        # Paint the first (black) frame now, before the rest of the start
        # (a few seconds of work on this thread): until then Windows shows
        # the new window white (2026-11-29). At most 1.5 s.
        _first_frame = [False]
        view.frameSwapped.connect(lambda: _first_frame.__setitem__(0, True))
        _deadline = time.monotonic() + 1.5
        while not _first_frame[0] and time.monotonic() < _deadline:
            app.processEvents()
            time.sleep(0.005)
        view.setOpacity(1.0)
    else:
        view.showFullScreen()
        # Hide the cursor in fullscreen kiosk mode. The legacy
        # krevon_player.py inherited this from mpv's cursor-autohide
        # option (mpv ran in its own window); the Qt player wraps
        # mpv via QQuickFramebufferObject inside a QQuickView, and
        # the cursor sits ON TOP of the rendered frame unless we
        # blank it explicitly. Kept off in --no-fullscreen mode so
        # devs can still click around in a windowed run.
        #
        # APP-WIDE override (not just view.setCursor): the QML scene and the
        # QtWebEngine child surfaces set their OWN cursors, so a view-only
        # blank left the pointer visible over them when a mouse was actually
        # present (seen on a Linux player running Cinnamon — a dev box with a
        # mouse; other players never move one). setOverrideCursor blanks the
        # whole app's pointer and is per-process, so quitting the player
        # restores the normal desktop cursor.
        # NB: QGuiApplication is the MODULE-LEVEL import (top of file) and
        # is already used earlier in main() as `app = QGuiApplication(...)`.
        # Do NOT import it locally here — that would make it a function
        # local and raise UnboundLocalError at the earlier use. Only QCursor
        # (not module-level) is imported locally.
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QCursor
        QGuiApplication.setOverrideCursor(QCursor(Qt.BlankCursor))
        view.setCursor(QCursor(Qt.BlankCursor))

    # Windows desktop app: the remote bridge runs in-process. (F11, the
    # pointer and the on-screen Window / Quit buttons are DesktopControls,
    # set up below once the scene is up.) Windows-only — the Linux/Mac
    # players are dedicated kiosks (byte-for-byte unchanged).
    if sys.platform.startswith("win"):
        # Auto-start the remote bridge IN-PROCESS (daemon thread) so the
        # packaged single-click app responds to the physical remote with no
        # separate process. Maps the same /player/* API the bridge always
        # has. Only act/suppress while Krevon is the active window. The
        # bridge module is pure-stdlib + requests (bundled via the spec);
        # load it by path so it works frozen (_MEIPASS) and from source.
        if not args.no_api and not args.no_remote:
            try:
                import importlib.util as _ilu
                from krevon.qt.platform_compat import resource_path
                _bpath = resource_path("windows", "remote_bridge", "bridge.py")
                _bspec = _ilu.spec_from_file_location("krevon_remote_bridge", _bpath)
                _bmod = _ilu.module_from_spec(_bspec)
                _bspec.loader.exec_module(_bmod)
                # The TV's own port: 7978 on a TV set up from December
                # 2026, 7979 before (the bridge's default), or what its
                # settings say.
                try:
                    _bport = int(manager.server_conf.get("server_port") or 7979)
                except Exception:  # noqa: BLE001
                    _bport = 7979
                # Typing keys go to the window while the on-screen
                # keyboard is open (windows/remote_bridge/bridge.py).
                from krevon.qt.settings_state import SettingsState as _SS
                _bmod.TYPING_ACTIVE = _SS.shared().kb_is_active
                _bmod.start_in_thread(player_url=f"http://127.0.0.1:{_bport}",
                                      foreground_only=True)
                globals()["_KEEPALIVE_REMOTE_BRIDGE_MOD"] = _bmod
                log.info("remote bridge auto-started in-process (from %s)", _bpath)
            except Exception as e:
                log.warning("remote bridge auto-start failed: %s", e)

    # Linux: a keyboard plugged into the TV works like its remote, with the
    # remote bridge's keys (krevon/qt/keyboard_input.py). The bridge itself
    # only drives a SofaBaton or a FLIRC, and takes them for itself, so a
    # remote is never handled twice (2026-12-04).
    if sys.platform.startswith("linux") and not args.no_api and not args.no_remote:
        try:
            _kport = int(manager.server_conf.get("server_port") or 7979)
        except Exception:  # noqa: BLE001
            _kport = 7979
        try:
            from krevon.qt.keyboard_input import make_filter
            from krevon.qt.settings_state import SettingsState as _SS
            _kfilter = make_filter(f"http://127.0.0.1:{_kport}", _SS.shared().kb_is_active)
            # On the window, not the application: an application-wide
            # filter sees every event in the process, and the player
            # crashed (SIGSEGV) as libmpv's renderer attached. Key
            # presses reach the window first anyway.
            view.installEventFilter(_kfilter)
            globals()["_KEEPALIVE_KEYBOARD_REMOTE"] = _kfilter
            log.info("keyboard: works as a remote (the remote bridge's keys)")
        except Exception as e:  # noqa: BLE001
            log.warning("keyboard remote not started: %s", e)
        # The remote bridge (SofaBaton / FLIRC) runs in this process, as on
        # Windows: nothing separate to install (2026-12-04). A box that runs
        # it as the sofabaton-u2-bridge service already keeps that one.
        import subprocess as _sp
        _svc = "sofabaton-u2-bridge.service"

        def _svc_is(verb):
            try:
                return _sp.run(["systemctl", "--user", verb, "--quiet", _svc],
                               timeout=5, check=False).returncode == 0
            except Exception:  # noqa: BLE001 — no systemd: no service either
                return False

        def _start_bridge_here():
            try:
                import importlib.util as _ilu
                _lbpath = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       "linux", "sofabaton_u2_bridge", "bridge.py")
                _lbspec = _ilu.spec_from_file_location("krevon_remote_bridge", _lbpath)
                _lbmod = _ilu.module_from_spec(_lbspec)
                _lbspec.loader.exec_module(_lbmod)
                _lbmod.start_in_thread(f"http://127.0.0.1:{_kport}")
                globals()["_KEEPALIVE_REMOTE_BRIDGE_MOD"] = _lbmod
                log.info("remote: the bridge runs in the player (SofaBaton / FLIRC)")
            except Exception as e:  # noqa: BLE001
                log.warning("remote bridge not started in the player: %s", e)

        def _choose_bridge():
            from krevon.remote_bridge_check import bridge_owner
            if bridge_owner(_svc_is) == "service":
                log.info("remote: the sofabaton-u2-bridge service drives it on this TV")
                return
            if _svc_is("is-enabled"):
                log.info("remote: the sofabaton-u2-bridge service is enabled but not running; "
                         "the player runs the bridge")
            _start_bridge_here()

        threading.Thread(target=_choose_bridge, name="remote-bridge-choice", daemon=True).start()

    root = view.rootObject()

    _on_linux = sys.platform.startswith("linux")
    if (sys.platform.startswith("win") or _on_linux) and root is not None:
        from krevon.qt.desktop_controls import DesktopControls
        from krevon.qt.desktop_controls import load_window_state as _lws
        _ws = _lws()
        globals()["_KEEPALIVE_DESKTOP_CONTROLS"] = DesktopControls(
            view, root,
            full_screen=_ws["full_screen"] and not args.no_fullscreen,
            geometry=_ws["geometry"],
            watch=view if _on_linux else None,
            start_hint=not _on_linux)
    if sys.platform.startswith("win") and root is not None:
        try:
            from krevon.qt import keep_running as _keep_running
            globals()["_KEEPALIVE_CLOSE_WATCH"] = _keep_running.install_close_watch(app)
        except Exception as e:  # noqa: BLE001
            log.info("close watch not set up: %s", e)

    # Setup overlay activation. Show the URL + token + (optional) QR
    # so the user can finish setup from a phone. Wired here right
    # after the QML scene is up so the overlay paints on the first
    # frame in setup-mode boots. Phase 5 of First-Run Wizard project.
    if is_setup_mode and root is not None:
        try:
            # The port this TV listens on (7978 for a TV not set up yet).
            from krevon import listen_port
            setup_port = listen_port.port(manager.server_conf)
        except (TypeError, ValueError):
            setup_port = 7978
        setup_url = _detect_local_setup_url(setup_port)
        setup_token = setup_state.current_token()
        # QR carries the URL with the token embedded as a query param
        # so the phone-side wizard auto-fills it (setup.js reads
        # ?token=).
        qr_payload = f"{setup_url}?token={setup_token}"
        qr_path = _generate_setup_qr_png(qr_payload) or ""
        try:
            root.setProperty("setupURL", setup_url)
            root.setProperty("setupToken", setup_token)
            # A file URL, not a path: "file://" + "C:\…" is no URL, and
            # the QR never showed on Windows (2026-11-29).
            root.setProperty(
                "setupQrUrl",
                QUrl.fromLocalFile(qr_path).toString() if qr_path else "",
            )
            root.setProperty("setupActive", True)
            log.info(
                "Setup overlay shown — url=%s token=%s qr=%s",
                setup_url, setup_token, qr_path or "(none)",
            )
        except Exception as e:
            log.warning("setup overlay activation raised: %s", e)

    mpv_item = root.findChild(MpvItem, "mpvItem") if root else None
    if mpv_item is None:
        log.error("MpvItem 'mpvItem' not found in QML scene")
        return 3

    # Phase 4: WebEngineView for web channels (Games browse, PPV
    # browse). Looked up the same way as MpvItem; tuner toggles
    # visible + sets url when entering a web channel.
    web_view = None
    if root:
        # findChild typed by class name string — WebEngineView is a
        # native QML/Qt type, not a Python class we registered.
        for child in root.findChildren(QObject):
            try:
                if child.objectName() == "webView":
                    web_view = child
                    break
            except Exception:
                continue
    web_bridge = None
    if web_view is None:
        log.warning("WebEngineView 'webView' not found in QML scene "
                    "— web channels will idle")
    else:
        from krevon.qt.web_bridge import WebViewBridge
        web_bridge = WebViewBridge(web_view)
        log.info("WebViewBridge ready — cross-thread signal pipeline up")

        # Bridge controller presses → web channels (games_tv_browse
        # navigation, etc). Eagerly start the input provider so pads
        # are tracked from boot — otherwise the channel-900 carousel
        # would only respond after the user first tunes to a game.
        # Provider also services calibration commands forwarded from
        # the API process via input_cmd_queue, and publishes state
        # to /tmp/krevon-input-state.json for the API process to read.
        try:
            from krevon.qt.libretro_input import get_input_provider
            input_provider = get_input_provider()
            if input_cmd_queue is not None:
                input_provider.set_command_queue(input_cmd_queue)
            if input_provider.start():
                def _bridge_press(port: int, action: str) -> None:
                    # Emitted from the input pump thread; signal
                    # delivery onto the GUI thread is handled by Qt's
                    # auto-connection (queued across threads).
                    web_bridge.request_controller_input.emit(port, action)
                input_provider.add_press_callback(_bridge_press)
                log.info(
                    "controller→web bridge wired "
                    "(SDL2 input provider → WebEngineView)"
                )
            else:
                log.warning(
                    "controller→web bridge skipped: SDL2 unavailable"
                )
        except Exception as e:
            log.warning("controller→web bridge wiring failed: %s", e)

    # Phase 5: locate the LibretroItem for emulator channels.
    libretro_item = root.findChild(LibretroItem, "libretroItem") if root else None
    if libretro_item is None:
        log.warning("LibretroItem 'libretroItem' not found in QML scene "
                    "— emulator channels will idle")

    # Wire master-direct streaming auth header before any HTTP play.
    secret = _maybe_get_media_secret()
    if secret:
        mpv_item.set_http_auth_secret(secret)
        log.info("HTTP mode: X-Krevon-Media-Auth header attached to mpv")
    _media_secret_applied = [secret or ""]

    def _apply_new_media_secret() -> None:
        """A new TV gets the master's media key only once an admin has
        approved it — after the player started — and the key can change.
        mpv kept the one from the start (none), so every video was
        refused (401) until a restart (Windows install test, 2026-11-29).
        Checked every 2 s with the pairing card; the tuner's own retry
        then plays."""
        try:
            from krevon.media_secret_refresh import _load_cached
            new = (_load_cached()[1] or "").strip()
        except Exception:  # noqa: BLE001
            return
        if new and new != _media_secret_applied[0]:
            mpv_item.set_http_auth_secret(new)
            _media_secret_applied[0] = new
            log.info("media key from the server is in — video can play")

    # House-wide loudness leveling: fetch master's loudness config and
    # apply the matching loudnorm af so this TV matches the browser
    # channels (and every other screen). Disabled / unreachable →
    # unfiltered. `af` is a global mpv property, so it survives every
    # channel change for the life of the process.
    # Hardware video decoding (main_config `player_hwdec`, default "no").
    try:
        from krevon.station_manager import StationManager as _SM_hw
        _hwdec = str((_SM_hw().server_conf or {}).get("player_hwdec")
                     or "no").strip()
        # Windows: the GPU decodes unless the owner said otherwise
        # (2026-12-05). auto-safe picked nvdec on an NVIDIA card and
        # d3d11va-copy on an AMD one, a third of the CPU of software for
        # 1080p H.264 and HEVC 10-bit, no frames dropped; anything the GPU
        # can't do falls back to software. A player_hwdec in the file,
        # "no" included, is the owner's and stands.
        from krevon.qt.platform_compat import default_hwdec, hwdec_in_file
        if hwdec_in_file(_SM_hw().station_io.main_config_path) is None:
            _hwdec = default_hwdec()
        if _hwdec == "direct":
            if _HWDEC_DIRECT:
                mpv_item.set_hwdec("auto-safe")
                log.info("hardware decoding: direct (Qt on EGL, the web channels on ANGLE)")
                from krevon.qt import direct_decoding as _dd_ok
                QTimer.singleShot(90_000, lambda: _dd_ok.confirm(
                    os.path.dirname(os.path.abspath(__file__))))
            elif _HWDEC_DIRECT_SKIPPED:
                log.warning("hardware decoding: 'direct' is not used on this start "
                            "(%s); decoding in software", _HWDEC_DIRECT_SKIPPED)
            elif not sys.platform.startswith("linux"):
                mpv_item.set_hwdec("auto-safe")
        elif _hwdec != "no":
            mpv_item.set_hwdec(_hwdec)
            log.info("hardware decoding: %s", _hwdec)
    except Exception as e:  # noqa: BLE001
        log.warning("hardware decoding setup failed: %s", e)

    _loud_af = _maybe_get_loudness_af()
    if _loud_af:
        mpv_item.set_audio_filter(_loud_af)
        log.info("loudness leveling active on this TV: %s", _loud_af)

    # ----- Hang watchdog: prove the event loop is turning -----
    # Both timers fire only from inside app.exec(), on this (the GUI)
    # thread. The first turn of the loop tells systemd start-up is done
    # (Type=notify; from then on WatchdogSec= counts); after that a ping
    # every few seconds says the loop is still turning. A deadlock, a
    # blocking call or a stuck graphics call on this thread stops the
    # pings, and systemd restarts the player — back on the same channel
    # (player_state_store). Nothing else is checked on purpose: see
    # install/systemd/krevon.service.d/ for why "is the video advancing"
    # is not.
    _alive_timer = QTimer()
    if service_notifier.enabled:
        def _event_loop_started():
            service_notifier.ready()
            service_notifier.ping()
            if service_notifier.watchdog_s:
                log.info(
                    "Hang watchdog on: systemd restarts the player if it "
                    "stops responding for %.0f s (ping every %.0f s)",
                    service_notifier.watchdog_s,
                    service_notifier.ping_interval_s,
                )
        QTimer.singleShot(0, _event_loop_started)
        _alive_timer.setInterval(int(service_notifier.ping_interval_s * 1000))
        _alive_timer.timeout.connect(service_notifier.ping)
        _alive_timer.start()

    # ----- One-shot playback path (Phase 2 holdover) -----
    if args.play_once:
        def _deferred_play():
            log.info("Deferred play firing: %s", args.play_once)
            mpv_item.play(args.play_once)
        QTimer.singleShot(500, _deferred_play)
        # No tuner; just run Qt event loop until manual quit.
        rc = app.exec()
        mpv_item.shutdown()
        return rc

    # ----- Spawn the tuner thread (skipped in setup mode) -----
    tuner = None
    _quit_dump_files = []   # the quit backstop's open stack file, if armed
    if not is_setup_mode:
        from krevon.qt.tuner import Tuner

        # Called from the tuner thread when an exit command arrives (the
        # Windows updater closing the player). The tuner thread makes no Qt
        # call: it sets a plain flag, and a timer on the GUI thread (made
        # here, so it runs here) quits the app — the same hand-over as the
        # setup-restart watcher's. QTimer.singleShot from the tuner thread
        # never fired (that thread has no event loop). Once the quit did
        # happen, the Windows player froze on the way out, every thread at
        # once (2026-12-03, testing Windows updates), hence the backstop.
        _quit_flag = threading.Event()
        _quit_poll = QTimer()
        _quit_poll.timeout.connect(lambda: _quit_flag.is_set() and app.quit())
        _quit_poll.start(200)

        def _request_quit():
            _quit_flag.set()
            # Backstop: if the player is still running 8 s from now, write
            # every thread's stack to runtime/quit-stacks.txt and end the
            # process. faulthandler's watchdog is a C thread: it fires even
            # when the Python threads are all blocked, as they were on
            # Windows (2026-12-03), where a Python timer never ran.
            try:
                f = open(os.path.join("runtime", "quit-stacks.txt"), "w")
                _quit_dump_files.append(f)
                faulthandler.dump_traceback_later(8.0, exit=True, file=f)
            except Exception as e:  # noqa: BLE001
                log.warning("quit backstop not armed: %s", e)

        tuner = Tuner(mpv_item, api_commands_queue, _request_quit,
                      web_bridge=web_bridge,
                      libretro_item=libretro_item,
                      transition_bridge=transition_bridge)
        # Defer tuner start until Qt has rendered first frame so
        # MPVRenderContext exists before play() lands.
        QTimer.singleShot(500, tuner.start)
        log.info("Tuner thread scheduled to start in 500ms")
    else:
        log.info("Tuner skipped (setup mode active)")

    # Channel-change black-flash wiring. Bridge.request_set_visible is
    # a Qt signal emitted from the tuner thread (show_black) or from
    # the per-frame slots (clear_on_first_frame); the slot below runs
    # on the GUI thread and mutates the QML rectangle's `visible`
    # property. Connections from mpv/libretro frame_swap_signal land
    # on the GUI thread directly (same thread as the slot owner) and
    # are idempotent on the bridge side so per-frame fan-in is safe.
    if transition_bridge is not None and root is not None:
        try:
            transition_overlay = None
            for child in root.findChildren(QObject):
                try:
                    if child.objectName() == "transitionBlackOverlay":
                        transition_overlay = child
                        break
                except Exception:
                    continue
            if transition_overlay is not None:
                def _on_transition_visible(v: bool) -> None:
                    # Drive `active` rather than `visible` — QML has
                    # an opacity Behavior on `active` that fades the
                    # rectangle in/out. `visible` is derived from
                    # opacity so it auto-falls-out after the fade.
                    try:
                        transition_overlay.setProperty("active", bool(v))
                    except Exception as ex:
                        log.warning(
                            "transitionBlackOverlay setProperty raised: %s", ex,
                        )
                transition_bridge.request_set_visible.connect(_on_transition_visible)
                # Per-frame fan-in. frame_swap_signal fires on every
                # rendered frame; clear_on_first_frame() is idempotent
                # so the cost is one boolean check + early-return when
                # nothing's to do.
                try:
                    mpv_item.frame_swap_signal.connect(
                        transition_bridge.clear_on_first_frame
                    )
                except Exception as ex:
                    log.warning(
                        "mpv frame_swap → transition clear wire failed: %s", ex,
                    )
                if libretro_item is not None:
                    try:
                        libretro_item.frame_swap_signal.connect(
                            transition_bridge.clear_on_first_frame
                        )
                    except Exception as ex:
                        log.warning(
                            "libretro frame_swap → transition clear wire failed: %s",
                            ex,
                        )
                log.info("transition-black overlay wired (channel-change flash)")
            else:
                log.warning(
                    "transitionBlackOverlay not found in QML scene — "
                    "black-flash disabled"
                )
        except Exception as e:
            log.warning("transition-black wiring raised: %s", e)

    # "Your server has an update" notice (2026-11-30): ask the server
    # once an hour; the card shows when the Guide or Settings opens
    # (krevon/qt/server_notice.py). A TV on the server's own computer
    # asks the check directly.
    try:
        if not is_setup_mode:
            from krevon.qt.server_notice import ServerNotice
            _notice_master = ""
            if manager.server_conf.get("role") == "player":
                _notice_master = (manager.server_conf.get("master_url") or "").strip()
            ServerNotice.shared().start_polling(_notice_master)
    except Exception as e:  # noqa: BLE001
        log.warning("server update notice not started: %s", e)

    # Master-down overlay. Player.qml's masterDownOverlay is hidden by
    # default; the MasterHealthMonitor poll thread emits transitions
    # which we route to the QML item's `visible` property via a
    # GUI-thread slot. Skipped for standalone deployments (role !=
    # player or no master_url).
    master_health_monitor = None
    try:
        if is_setup_mode:
            log.info("Master health monitor skipped (setup mode active)")
            raise _SkipMonitor()
        is_player_role = manager.server_conf.get("role") == "player"
        master_url = (manager.server_conf.get("master_url") or "").strip()
        master_overlay = None
        if root:
            for child in root.findChildren(QObject):
                try:
                    if child.objectName() == "masterDownOverlay":
                        master_overlay = child
                        break
                except Exception:
                    continue
        if is_player_role and master_url and master_overlay is not None:
            from krevon.qt.master_health import MasterHealthMonitor

            def _on_master_state(reachable: bool) -> None:
                # Slot runs on GUI thread (queued connection across
                # the poll thread → main thread). Show overlay when
                # unreachable, hide when back.
                try:
                    master_overlay.setProperty("visible", not reachable)
                except Exception as ex:
                    log.warning(
                        "masterDownOverlay setProperty raised: %s", ex,
                    )

            master_health_monitor = MasterHealthMonitor(master_url)
            master_health_monitor.master_reachable.connect(_on_master_state)
            master_health_monitor.start()
        elif not (is_player_role and master_url):
            log.info(
                "master health monitor skipped (standalone or no master_url)"
            )
        elif master_overlay is None:
            log.warning(
                "masterDownOverlay not found in QML scene — overlay disabled"
            )
    except _SkipMonitor:
        pass  # setup mode: already logged as skipped above
    except Exception as e:
        log.warning("master health monitor wiring raised: %s", e)

    # ----- Signal handling -----
    # Qt + libmpv + QtWebEngine occasionally hang on graceful
    # shutdown — libmpv's audio thread doesn't yield, or a
    # QtWebEngineProcess subprocess defunctifies. Without a watchdog,
    # the parent stays in app.exec() forever and an orphan mpv audio
    # sink keeps playing after `systemctl stop krevon`.
    #
    # Two-tier shutdown:
    #   1. Schedule app.quit() on the Qt event loop — graceful path,
    #      runs the post-app.exec() teardown (master_health.stop,
    #      tuner.stop, mpv.terminate, api_proc.join).
    #   2. Watchdog timer: if the process is still alive 8s after the
    #      signal, force-exit via os._exit(). Bypasses Qt cleanup but
    #      kills audio + zombie children. systemd's KillMode=mixed
    #      then SIGKILLs the control group as a final safety net.
    _signal_received = [False]
    def _signal_handler(sig, frame):
        if _signal_received[0]:
            log.critical("Second signal received — abort()")
            os._exit(2)
        _signal_received[0] = True
        log.critical("Received signal %s — shutting down",
                     signal.Signals(sig).name if isinstance(sig, int) else sig)
        QTimer.singleShot(0, app.quit)

        def _watchdog_force_exit():
            log.critical("Graceful shutdown timed out (8s) — forcing exit")
            os._exit(1)
        watchdog = threading.Timer(8.0, _watchdog_force_exit)
        watchdog.daemon = True
        watchdog.start()

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    # Test hook for the hang watchdog, off unless the service was started
    # with KREVON_DEBUG_HANG_SIGNAL=1: SIGUSR1 then blocks this (the GUI)
    # thread for ten minutes — a real hang as systemd sees it: the picture
    # freezes, the tuner and the sound carry on, the pings stop. Python
    # runs signal handlers on the main thread, which here is the GUI
    # thread. Without the variable no handler is installed.
    if os.environ.get("KREVON_DEBUG_HANG_SIGNAL") == "1":
        def _debug_hang(_sig, _frame):
            log.warning("KREVON_DEBUG_HANG_SIGNAL: blocking the GUI thread "
                        "for 600 s to test the hang watchdog")
            time.sleep(600)
        signal.signal(signal.SIGUSR1, _debug_hang)
        log.warning("KREVON_DEBUG_HANG_SIGNAL=1: SIGUSR1 will hang the "
                    "player on purpose (test setting — remove it afterwards)")

    # Setup-mode restart watcher. The API subprocess writes
    # /tmp/krevon-setup-restart after /system/setup/save; we poll
    # because Python signal delivery is starved while Qt's C++ event
    # loop runs (PySide gotcha — SIGTERM to the parent simply
    # doesn't fire the handler until Python next gets a tick, which
    # may be never under a busy QML scene). A 1s QTimer is dirt-
    # cheap and always wakes the Python interpreter.
    #
    # Unlink the marker IMMEDIATELY on detection (not in the late
    # teardown block) so even if shutdown raises somewhere along
    # the way the next boot doesn't see the marker and crash-loop.
    # Set a flag so main()'s exit code becomes 75 (non-zero) for
    # systemd's Restart=on-failure to actually fire.
    # Pairing card. The pairing agent (API process) publishes where this
    # TV's pairing stands in runtime/pairing_state.json; mirror it into
    # the QML scene. Only when the master REQUIRES pairing, and only
    # while the state is fresh (a file left by an earlier run says nothing).
    _pairing_timer = QTimer()
    _pairing_shown = [""]
    # A new TV has none of the server's channels until its first sync
    # (runtime/.last_sync, written by every successful sync): until then
    # the card says it is getting them, and when they are in, the Guide is
    # loaded again with the whole lineup. Before, a new TV came up showing
    # only its six built-in channels for a minute (2026-11-29).
    from krevon import sync_progress as _sp
    _last_sync_path = _sp.last_sync_path(manager.server_conf.get("db_path"))
    _first_sync_waiting = [not os.path.exists(_last_sync_path)]
    _sync_shown = [None]
    _player_started = time.time()

    def _show_sync_progress() -> None:
        """Words and bar for the 'Getting your channels' card, from the
        sync's progress file (krevon/sync_progress.py). A file from before
        this player started, or not touched for two minutes, is from a sync
        that stopped (closed mid-way): the next one starts within a minute,
        so the card says it is waiting."""
        progress = _sp.read()
        updated = float(progress.get("updated") or 0)
        if updated < _player_started or time.time() - updated > 120:
            progress = {}
        words, frac = _sp.describe(progress)
        if (words, frac) == _sync_shown[0] or root is None:
            return
        _sync_shown[0] = (words, frac)
        try:
            root.setProperty("pairingDetail", words)
            root.setProperty("pairingProgress", float(frac))
        except Exception as ex:  # noqa: BLE001
            log.info("sync progress setProperty raised: %s", ex)

    def _check_pairing_state():
        _apply_new_media_secret()
        status = name = code = ""
        try:
            from krevon import master_pairing
            st = master_pairing.state()
            age = time.time() - float(st.get("updated") or 0)
            if st.get("required") and (
                    (st.get("status") == "waiting" and age < 30)
                    or (st.get("status") == "denied" and age < 330)):
                status = str(st.get("status"))
                name = str(st.get("name") or "")
                code = str(st.get("code") or "")
        except Exception:  # noqa: BLE001
            pass
        if not status and _first_sync_waiting[0]:
            if os.path.exists(_last_sync_path):
                _first_sync_waiting[0] = False
                log.info("first sync done — loading the Guide again with the whole lineup")
                if api_commands_queue is not None:
                    api_commands_queue.put({"command": "guide"})
            else:
                status = "syncing"
                _show_sync_progress()
        key = f"{status}|{name}|{code}"
        if key == _pairing_shown[0] or root is None:
            return
        _pairing_shown[0] = key
        try:
            root.setProperty("pairingName", name)
            root.setProperty("pairingCode", code)
            root.setProperty("pairingStatus", status)
        except Exception as ex:  # noqa: BLE001
            log.warning("pairing card setProperty raised: %s", ex)

    if manager.server_conf.get("role") == "player":
        # Where the admin approves this TV, for the pairing card.
        _server = (manager.server_conf.get("master_url") or "").strip().rstrip("/")
        for _scheme in ("http://", "https://"):
            if _server.startswith(_scheme):
                _server = _server[len(_scheme):]
        if root is not None:
            root.setProperty("pairingServer", _server)
        _pairing_timer.timeout.connect(_check_pairing_state)
        _pairing_timer.start(1000)

    _setup_restart_seen = [False]  # box so closure can mutate
    _setup_restart_timer = QTimer()
    _restart_marker_path = setup_state.RESTART_MARKER_PATH
    def _check_setup_restart():
        if not os.path.exists(_restart_marker_path):
            return
        log.info(
            "setup-restart marker detected — quitting Qt to start again "
            "in normal mode"
        )
        try:
            os.unlink(_restart_marker_path)
        except OSError as e:
            log.warning("setup-restart unlink failed: %s", e)
        _setup_restart_seen[0] = True
        app.quit()
    _setup_restart_timer.timeout.connect(_check_setup_restart)
    _setup_restart_timer.start(1000)

    # ----- Run Qt event loop -----
    rc = app.exec()

    # ----- Shutdown sequence -----
    log.info("Qt event loop exited (rc=%s); tearing down", rc)
    # Windows: take the remote's keyboard hook out of Windows' input
    # handling before the process ends (it crashed exits now and then).
    _bridge = globals().get("_KEEPALIVE_REMOTE_BRIDGE_MOD")
    if _bridge is not None:
        try:
            _bridge.stop_in_thread()
        except Exception as e:  # noqa: BLE001
            log.info("remote bridge stop: %s", e)
    if master_health_monitor is not None:
        try:
            master_health_monitor.stop()
        except Exception as e:
            log.warning("master_health stop raised: %s", e)
    try:
        if tuner is not None:  # setup mode has no tuner
            tuner.stop()
    except Exception as e:
        log.warning("tuner.stop raised: %s", e)
    try:
        mpv_item.shutdown()
    except Exception as e:
        log.warning("mpv shutdown raised: %s", e)
    if shutdown_queue is not None:
        try:
            shutdown_queue.put("shutdown")
        except Exception:
            pass
    if api_proc is not None:
        try:
            api_proc.join(timeout=5)
        except Exception:
            pass
    # Windows: close the Job Object. If the child didn't honor the graceful
    # shutdown within the join timeout, KILL_ON_JOB_CLOSE terminates it now
    # rather than leaving it orphaned. No-op / None on Linux.
    if api_job is not None:
        from krevon.qt.platform_compat import close_kill_on_close_job
        close_kill_on_close_job(api_job)
    if log_listener is not None:
        try:
            log_listener.stop()
        except Exception:
            pass
    try:
        faulthandler.cancel_dump_traceback_later()
        for f in _quit_dump_files:      # Windows won't delete an open file
            f.close()
        stacks = os.path.join("runtime", "quit-stacks.txt")
        if os.path.exists(stacks) and os.path.getsize(stacks) == 0:
            os.unlink(stacks)
    except Exception:  # noqa: BLE001
        pass

    # Setup-mode restart hook: if the QTimer detected the
    # /tmp/krevon-setup-restart marker (and unlinked it), exit non-
    # zero so systemd's Restart=on-failure actually fires and
    # brings us back into normal mode with the freshly-written
    # config. The marker itself is already gone — this just sets
    # the exit code based on the flag the QTimer flipped.
    if _setup_restart_seen[0]:
        if _started_by_systemd():
            log.info("setup-restart was triggered → exiting rc=75 for systemd restart")
            rc = 75  # non-zero, not in unit's RestartPreventExitStatus list
        else:
            # Nothing would start the player again (Windows, or started
            # by hand): it starts a fresh copy of itself on the way out.
            # Before this, a Windows player closed after first-run setup
            # and stayed closed (2026-11-29).
            log.info("setup-restart was triggered → starting a fresh copy in normal mode")
            _RELAUNCH[0] = True
            rc = 0

    log.info("player exit rc=%s", rc)
    # End the process from here, with everything main() made still held:
    # returning first releases the Qt app, the views, the web engine and
    # libmpv one by one, and on Windows that kept the finished player (and,
    # through it, its API server) alive for about 27 s (2026-12-03).
    _leave(rc)
    return rc


# Set by main() when the player should start again after it exits (first-run
# setup finished and no service manager will restart it).
_RELAUNCH = [False]

# Per-run values handed to child processes through the environment; a fresh
# copy of the player makes its own.
_PER_RUN_ENV = ("KREVON_SETUP_TOKEN", "KREVON_WEBVIEW_TOKEN")


def _started_by_systemd() -> bool:
    """systemd sets $INVOCATION_ID for every unit it starts, so a player
    run as the krevon service has it and one started any other way
    (Windows, by hand) does not."""
    return bool(os.environ.get("INVOCATION_ID"))


def _relaunch_command() -> list:
    """The command that started this player: the frozen exe itself, or
    Python with this script."""
    if getattr(sys, "frozen", False):
        return [sys.executable] + sys.argv[1:]
    return [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:]


def _start_fresh_copy() -> None:
    """Start a new player that outlives this one, with none of this run's
    per-run values. A frozen (PyInstaller) build is told to set itself up
    from scratch rather than reuse this process's unpacked state."""
    import subprocess
    env = {k: v for k, v in os.environ.items() if k not in _PER_RUN_ENV}
    if getattr(sys, "frozen", False):
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    # The new copy's console output goes to runtime/player-console.log,
    # beside krevon.log: a copy that died before its own logging started
    # left no trace at all when this was /dev/null (clean install test,
    # Ubuntu 26.04, 2026-12-04). Started over past 5 MB.
    out = subprocess.DEVNULL
    try:
        path = os.path.join("runtime", "player-console.log")
        big = os.path.exists(path) and os.path.getsize(path) > 5 * 1024 * 1024
        out = open(path, "w" if big else "a", encoding="utf-8")
    except OSError:
        pass
    kwargs = {"env": env, "close_fds": True, "stdin": subprocess.DEVNULL,
              "stdout": out, "stderr": subprocess.STDOUT if out is not subprocess.DEVNULL
              else subprocess.DEVNULL}
    if sys.platform == "win32":
        kwargs["creationflags"] = (subprocess.DETACHED_PROCESS
                                   | subprocess.CREATE_NEW_PROCESS_GROUP)
        # This player is in front; let the new one come to the front too.
        # Otherwise Windows keeps it behind, and the taskbar stayed over
        # the full-screen player until it was clicked (2026-11-29).
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            user32.AllowSetForegroundWindow.argtypes = (wintypes.DWORD,)
            user32.AllowSetForegroundWindow(0xFFFFFFFF)  # ASFW_ANY
        except Exception:  # noqa: BLE001 — the restart matters more
            pass
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(_relaunch_command(), **kwargs)
    finally:
        if out is not subprocess.DEVNULL:
            out.close()   # the new copy has its own handle on the file


def _leave(rc) -> None:
    """Exit without Python's finalizers. python-mpv's MPV.__del__ would
    terminate libmpv while Qt's render thread still holds its render
    context, and libmpv aborts the process — a SIGABRT core dump on
    every stop (a Linux player, 2026-11-23). By now everything Krevon owns is
    shut down (tuner, master health, API server); only libmpv and Qt
    are left, and the OS reclaims them. A fresh copy, when one is due,
    starts at the very end so this one has let go of everything first."""
    try:
        logging.shutdown()
        sys.stdout.flush()
        sys.stderr.flush()
        if _RELAUNCH[0]:
            try:
                _start_fresh_copy()
            except Exception:  # noqa: BLE001 — never block the exit
                pass
    finally:
        code = rc if isinstance(rc, int) else 0
        if sys.platform == "win32":
            # os._exit still runs every DLL's detach routine, and Qt /
            # QtWebEngine's, with their threads alive, ended every Windows
            # exit in a crash report (fail-fast 0xC0000602, 2026-11-29).
            # Ending the process outright skips them.
            # The handle is 64 bits: without these types ctypes passed it as
            # a 32-bit int, TerminateProcess failed without a word and the
            # crashing exit below ran after all (2026-11-29).
            try:
                import ctypes
                from ctypes import wintypes
                k32 = ctypes.windll.kernel32
                k32.GetCurrentProcess.restype = wintypes.HANDLE
                k32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
                k32.TerminateProcess.restype = wintypes.BOOL
                k32.TerminateProcess(k32.GetCurrentProcess(), code)
            except Exception:  # noqa: BLE001 — fall back to the plain exit
                pass
        os._exit(code)


if __name__ == "__main__":
    # REQUIRED for a PyInstaller-frozen build: the API-server child is
    # multiprocessing-SPAWNED, which re-launches this same exe. Without
    # freeze_support() the child would re-run main() and open another GUI
    # (an infinite spawn of windows). It's a no-op when not frozen, so it's
    # safe on Linux/source too. Must be the first thing in __main__.
    multiprocessing.freeze_support()
    _leave(main())
