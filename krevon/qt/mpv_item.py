"""QQuickFramebufferObject that hosts an embedded libmpv instance.

The whole "video plays inside our own Qt-owned window" capability of
the new Linux player boils down to this one class. libmpv writes
video frames into the OpenGL FBO that Qt provides each paint cycle
via ``MPVRenderContext.render(opengl_fbo=...)``.

Why this design instead of QtMultimedia
---------------------------------------
QtMultimedia in Qt 6 uses an FFmpeg backend with a higher-level API
that doesn't expose:
  * libmpv-specific knobs we use today (vo / hwdec / http-header-fields
    for master-direct streaming auth / input-ipc-server for the API
    socket the iOS Remote talks to)
  * Property-level control parity with the existing krevon_player

Going direct to libmpv via the render API keeps every libmpv
property we currently rely on, while gaining the single-window
architecture Qt provides for free.

Lifecycle
---------
    item = MpvItem()
    item.set_http_auth_secret(secret)   # optional
    item.play("http://master/...")
    ...
    item.shutdown()                     # stops playback; idempotent

Threading
---------
- ``MpvItem`` lives on the QML / GUI thread. Property setters,
  play(), command dispatch all run there.
- ``MpvRenderer`` lives on the Qt render thread. ``render()`` runs
  there and is the only place we touch ``MpvRenderContext``.
- libmpv's update callback fires on libmpv's own thread; we marshal
  back to the GUI thread via a ``Signal.emit`` (Qt queues it).

References
----------
- mpv render API: https://github.com/mpv-player/mpv/blob/master/libmpv/render.h
- python-mpv ``MpvRenderContext``: site-packages/mpv.py
- Spike that proved this architecture: 2026-04-26 evening,
  ``/tmp/qt_p2_probe.py`` on Linux test rig
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
import re
from typing import Optional

import mpv  # python-mpv (libmpv ctypes wrapper)
from krevon.qt import platform_compat
from PySide6.QtCore import QObject, Signal, Slot
from PySide6.QtGui import QOpenGLContext
from PySide6.QtQuick import QQuickFramebufferObject

_log = logging.getLogger("Krevon.qt.mpv_item")

# Expand a stored ISO-639 audio-language code into an mpv `alang`
# priority list covering common variants, so a show tagged "eng"
# matches files whose tracks are tagged "en"/"english" too.
_ALANG_EXPANSION = {
    "eng": "eng,en,english", "en": "eng,en,english",
    "english": "eng,en,english",
    "jpn": "jpn,ja,jp,japanese", "ja": "jpn,ja,jp,japanese",
    "jp": "jpn,ja,jp,japanese", "japanese": "jpn,ja,jp,japanese",
    "spa": "spa,es,spanish", "fra": "fra,fre,fr,french",
}


def _alang_list(code: Optional[str]) -> str:
    c = (code or "").strip().lower()
    return _ALANG_EXPANSION.get(c, c)


# Path used by the API server (krevon/server/api/player.py:_mpv_ipc)
# to send mpv property reads + writes via JSON IPC. Must match the
# legacy player's path (krevon/station_player.py:139) so the API code
# is identical across Qt and legacy players.
_MPV_IPC_PATH = platform_compat.mpv_ipc_path()  # /tmp socket (Linux) / named pipe (Windows)


# ---------------------------------------------------------------------------
# Sticky subtitle preference (in-process, per-channel)
# ---------------------------------------------------------------------------
# mpv re-applies the init defaults (sid=no, sub-auto=no) on every loadfile,
# which silently undid the user's CC-toggle every time the playlist advanced
# (show → commercial → show came back with subs off). We mirror the user's
# choice here and re-assert sid on every MPV_EVENT_FILE_LOADED while this
# flag is True. Channel change clears the flag (see tuner.py) so a fresh
# tune-in still starts subs-off as designed.
#
# Lives at module scope so the FastAPI handler (player.py:subtitles_toggle)
# and the file-loaded event callback (registered below in MpvItem) can share
# state without holding a reference to the MpvItem instance.

# 2026-06-10 CROSS-PROCESS FIX: these used to be plain module globals,
# but the API server runs in a SEPARATE multiprocessing.Process — the
# /player/subtitles/toggle handler mutated ITS copy while the GUI
# process's file-loaded callback still saw subs-off and actively forced
# sid="no" on every clip transition, so CC enabled from the remote
# reverted at the next clip (the exact bug the sticky mechanism was
# built to fix). State now lives in a small /tmp JSON (the adult_gate
# pattern); both processes read/write it. Reads are one tiny file open
# at clip-transition / toggle frequency — negligible.
_STICKY_STATE_PATH = platform_compat.temp_path("krevon-sticky-subs.json")
_STICKY_DEFAULTS = {"on": False, "lang": None, "user_touched": False}


# fcntl is POSIX-only (no Windows). Guard so the cross-process sticky-
# subs state file degrades to an unserialized read-modify-write on
# Windows instead of raising ModuleNotFoundError on every channel
# change / file load / CC toggle (which silently broke subtitles on
# the Windows player).
try:
    import fcntl  # type: ignore
    _HAVE_FCNTL = True
except Exception:
    _HAVE_FCNTL = False


def _read_sticky_state() -> dict:
    try:
        with open(_STICKY_STATE_PATH, "r") as f:
            if _HAVE_FCNTL:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_SH)
                except OSError:
                    pass
            data = json.load(f)
        out = dict(_STICKY_DEFAULTS)
        if isinstance(data, dict):
            out.update({k: data.get(k, out[k]) for k in out})
        return out
    except (OSError, ValueError):
        return dict(_STICKY_DEFAULTS)


def _update_sticky_state(**updates) -> None:
    """Read-modify-write under an EXCLUSIVE lock on a sentinel lockfile
    (the GUI and API processes both write), then atomic-replace."""
    lock_path = _STICKY_STATE_PATH + ".lock"
    if not _HAVE_FCNTL:
        # Windows: no fcntl. Single-instance mutex + per-process lock
        # cover the on-device path; degrade to an unserialized RMW.
        # The other process reading the file at that moment makes the
        # replace fail ("Access is denied"): try again a few times, as
        # this is a short read (release review 2026-12-04: a WARNING and
        # a lost subtitle choice).
        import time as _time
        tmp = _STICKY_STATE_PATH + f".tmp.{os.getpid()}"
        for attempt in range(5):
            try:
                state = _read_sticky_state()
                state.update(updates)
                with open(tmp, "w") as f:
                    json.dump(state, f)
                os.replace(tmp, _STICKY_STATE_PATH)
                return
            except PermissionError:
                _time.sleep(0.05 * (attempt + 1))
            except OSError as e:
                _log.warning("sticky-subs state write failed: %s", e)
                return
        _log.info("sticky-subs state not saved: the file stayed in use")
        try:
            os.remove(tmp)
        except OSError:
            pass
        return
    try:
        with open(lock_path, "w") as lk:
            try:
                fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            except OSError:
                pass
            state = _read_sticky_state()
            state.update(updates)
            tmp = _STICKY_STATE_PATH + f".tmp.{os.getpid()}"
            with open(tmp, "w") as f:
                json.dump(state, f)
            os.replace(tmp, _STICKY_STATE_PATH)
    except OSError as e:
        _log.warning("sticky-subs state write failed: %s", e)


def set_sticky_subs(on: bool) -> None:
    """Called from /player/subtitles/toggle after we flip mpv's `sid`."""
    _update_sticky_state(on=bool(on))


def set_sticky_sub_lang(lang: Optional[str]) -> None:
    """Target a specific subtitle LANGUAGE for the per-file re-assertion
    (None = fall back to first track)."""
    _update_sticky_state(lang=(lang or "").strip().lower() or None)


def clear_sticky_subs() -> None:
    """Called from tuner.py on channel change so a fresh tune starts off
    and forgets any per-channel subtitle override."""
    _update_sticky_state(on=False, lang=None, user_touched=False)


def mark_sub_user_touched() -> None:
    _update_sticky_state(user_touched=True)


def sub_user_touched() -> bool:
    return bool(_read_sticky_state()["user_touched"])


def is_sticky_subs_on() -> bool:
    return bool(_read_sticky_state()["on"])


def sticky_sub_lang() -> Optional[str]:
    return _read_sticky_state()["lang"]


def _sub_lang_alias_set(code: Optional[str]) -> set:
    c = (code or "").strip().lower()
    if not c:
        return set()
    return set(_alang_list(c).split(","))


# libmpv passes get_proc_address through libmpv/render_gl.h as a
# C function pointer with signature `void *(*)(void *ctx, const
# char *name)`. python-mpv requires it pre-wrapped as a ctypes
# CFUNCTYPE instance — a plain Python callable will be rejected
# at the type-marshalling layer with
# "TypeError: expected CFunctionType instance, got function".
_GET_PROC_ADDRESS_T = ctypes.CFUNCTYPE(
    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p,
)


@_GET_PROC_ADDRESS_T
def _get_proc_address(_ctx, name_b):
    """Resolve an OpenGL function pointer by name. Called by libmpv
    once per GL function it needs during render-context init.
    Runs on the Qt render thread (the only thread on which
    QOpenGLContext.currentContext() returns non-None for our FBO)."""
    glctx = QOpenGLContext.currentContext()
    if glctx is None:
        return 0
    name = name_b.decode("utf-8") if isinstance(name_b, bytes) else name_b
    addr = glctx.getProcAddress(name)
    if not addr:
        return 0
    try:
        return int(addr)
    except (TypeError, ValueError):
        return 0


# The display handed to libmpv's render context, so its hardware decoder can
# give frames to OpenGL directly instead of copying them back (2026-12-04).
# Only when asked for: QT_XCB_GL_INTEGRATION=xcb_egl set by hand (X11), or
# KREVON_MPV_WAYLAND_DISPLAY=1 (Wayland). Not on by default yet; see the
# note at QT_QPA_PLATFORM in krevon_player_qt.py. Opened once for the
# process and never closed: libmpv keeps using it.
_NATIVE_DISPLAY: dict = {}


def _native_display_params() -> dict:
    """{"x11_display": ptr} on X11 with Qt on EGL, {"wl_display": ptr} on
    Wayland; empty otherwise, or when the display cannot be opened (libmpv
    then decodes in software or copies, as before)."""
    if not sys.platform.startswith("linux"):
        return {}
    if "params" in _NATIVE_DISPLAY:
        return _NATIVE_DISPLAY["params"]
    params: dict = {}
    qpa = os.environ.get("QT_QPA_PLATFORM", "")
    try:
        import ctypes
        if qpa.startswith("xcb") and os.environ.get("QT_XCB_GL_INTEGRATION") == "xcb_egl":
            xlib = ctypes.CDLL("libX11.so.6")
            xlib.XOpenDisplay.restype = ctypes.c_void_p
            xlib.XOpenDisplay.argtypes = (ctypes.c_char_p,)
            ptr = xlib.XOpenDisplay(None)
            if ptr:
                params = {"x11_display": ptr}
        elif qpa.startswith("wayland") and os.environ.get("KREVON_MPV_WAYLAND_DISPLAY") == "1":
            wl = ctypes.CDLL("libwayland-client.so.0")
            wl.wl_display_connect.restype = ctypes.c_void_p
            wl.wl_display_connect.argtypes = (ctypes.c_char_p,)
            ptr = wl.wl_display_connect(None)
            if ptr:
                params = {"wl_display": ptr}
    except Exception as e:  # noqa: BLE001 — software decoding still works
        _log.info("display for hardware decoding not opened: %s", e)
        params = {}
    _NATIVE_DISPLAY["params"] = params
    return params


# Hold a strong reference to the wrapped CFUNCTYPE so it isn't
# garbage-collected while libmpv holds the function pointer.
# Without this, the SECOND OpenGL call after init can crash
# because the function pointer libmpv stored points at freed memory.
_PROC_ADDRESS_KEEPALIVE = _get_proc_address


class _MpvRenderer(QQuickFramebufferObject.Renderer):
    """The synchronous render side of MpvItem. Lives on the Qt
    render thread. Owns the MpvRenderContext."""

    _logged_first_render = False  # one-shot diagnostic flag

    def __init__(self, item: "MpvItem") -> None:
        super().__init__()
        self._item = item
        self._mpv = item.mpv
        self._ctx: Optional[mpv.MpvRenderContext] = None

    def _ensure_ctx(self) -> None:
        if self._ctx is not None:
            return
        try:
            self._ctx = mpv.MpvRenderContext(
                self._mpv,
                "opengl",
                opengl_init_params={"get_proc_address": _get_proc_address},
                **_native_display_params(),
            )
            # Trigger Qt repaint whenever libmpv signals a new
            # frame. update_cb fires on libmpv's render thread; the
            # Signal.emit marshals back to the GUI thread.
            self._ctx.update_cb = self._item.frame_swap_signal.emit
            _log.info("MpvRenderContext attached")
        except Exception as e:
            _log.error("MpvRenderContext create failed: %s", e)
            self._ctx = None

    def render(self) -> None:
        if not _MpvRenderer._logged_first_render:
            _MpvRenderer._logged_first_render = True
            _log.info("MpvItem.render() first call (GL context present=%s)",
                      QOpenGLContext.currentContext() is not None)
        self._ensure_ctx()
        if self._ctx is None:
            return
        fbo = self.framebufferObject()
        if fbo is None:
            return
        sz = fbo.size()
        # flip_y omitted intentionally — for PySide6 / Qt 6 +
        # QQuickFramebufferObject the natural Y orientation is
        # already correct. Setting flip_y=True inverts it (verified
        # on Mint XFCE / Mesa Intel ADL-N during the 2026-04-26
        # spike).
        try:
            self._ctx.render(
                opengl_fbo={
                    "w": sz.width(),
                    "h": sz.height(),
                    "fbo": fbo.handle(),
                },
            )
        except Exception as e:
            _log.warning("MpvRenderContext.render raised: %s", e)

    def synchronize(self, item) -> None:
        # Called on the GUI thread while the render thread is blocked.
        # Currently nothing to copy across — _item is shared.
        pass


class MpvItem(QQuickFramebufferObject):
    """QML-instantiable item that embeds a libmpv player.

    Public surface:
      * ``play(path_or_url)`` — start playback
      * ``stop()`` — stop current playback (mpv stays alive)
      * ``set_http_auth_secret(secret)`` — wire master-direct
        streaming X-Krevon-Media-Auth header before any HTTP play
      * ``send_command(*args)`` — pass-through to libmpv command
        (e.g. loadfile / playlist-clear / cycle / show-text)
      * ``mpv`` (attribute) — raw python-mpv MPV instance for the
        rest of the player code that needs property access
      * ``shutdown()`` — terminate libmpv (called at app exit)

    Signals:
      * ``frame_swap_signal()`` — fires when libmpv has a new frame
        (internal, used to drive Qt repaint)
    """

    frame_swap_signal = Signal()

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        # libmpv setup. vo=libmpv is REQUIRED to route frames through
        # the render context. terminal=False keeps stdout clean.
        # input_default_bindings=False because we own input dispatch.
        # log_handler is intentionally minimal in M2 — Phase 3 wires
        # up Krevon logger output.
        #
        # input-ipc-server opens a Unix socket so the API server
        # (krevon_server, in a sibling process) can read mpv properties +
        # send commands via JSON IPC. /player/subtitles/*, /player/audio/*,
        # /player/seek/* and the iOS Remote CC button ALL use this
        # socket. Without it those routes 503. Same path the legacy
        # krevon_player.py uses (krevon/station_player.py:139) so the API
        # code (krevon_server/api/player.py:_mpv_ipc) is identical across
        # players.
        #
        # NOTE: keyword name is `input_ipc_server`, NOT `ipc_socket`.
        # python-mpv (the libmpv library binding the Qt player uses)
        # passes any unknown kwarg to mpv as a `--key=value` option;
        # the option name in mpv is `input-ipc-server`. The legacy
        # player uses `mpv-jsonipc` (different package — spawns mpv as
        # a child) which DOES expose an `ipc_socket=` constructor kwarg.
        # Easy to confuse; don't.
        #
        # Single-instance lock at krevon_player_qt.py guarantees no two
        # Qt players run; stale-socket cleanup on startup handles an
        # unclean exit.
        # Unlink unconditionally; ENOENT is fine, anything else is
        # logged. The earlier exists()-then-unlink form was TOCTOU
        # against a concurrent player startup (single-instance lock
        # SHOULD prevent that, but defense in depth — the lockfile
        # can be stale after SIGKILL).
        try:
            os.unlink(_MPV_IPC_PATH)
        except FileNotFoundError:
            pass
        except OSError as e:
            _log.warning("could not unlink stale mpv socket %s: %s",
                         _MPV_IPC_PATH, e)
        self.mpv = mpv.MPV(
            vo="libmpv",
            terminal=False,
            input_default_bindings=False,
            input_ipc_server=_MPV_IPC_PATH,
            # mpv's own warnings and errors (HTTP/demux/decode/vo) go in
            # the player log at INFO: visible in the file (at DEBUG the
            # INFO handler dropped them, hiding e.g. a 401 on a master
            # stream), without counting as the player's own warnings —
            # a stream hiccup mpv recovers from is not a Krevon fault.
            log_handler=lambda level, prefix, text: _log.info(
                "mpv[%s] %s", level, text.strip(),
            ),
            msg_level="all=warn",
            # --- Network tuning for remote (Cloudflare-tunnel) playback ---
            # The on-device player streams everything from the master over
            # HTTP; off-LAN that is the tunnel (~150ms TTFB per request). A
            # seek into an MKV issues several range requests, so KEEP THE TLS
            # CONNECTION ALIVE across them (multiple_requests=1) instead of
            # re-handshaking each (~62ms saved per request) -- the single
            # biggest channel-change speedup over the tunnel. reconnect* rides
            # out transient tunnel drops instead of stalling. A deeper demuxer
            # cache absorbs tunnel jitter so playback does not micro-stall
            # mid-clip. All no-ops on the LAN (fills instantly).
            # TODO promote: apply the same to the Mac (krevon-apple
            # VideoPlayer) + the Linux players when moving this off Windows.
            stream_lavf_o=("multiple_requests=1,reconnect=1,"
                           "reconnect_streamed=1,reconnect_delay_max=5"),
            cache="yes",
            demuxer_readahead_secs=15,
            demuxer_max_bytes="48MiB",
            # Force precise (frame-accurate) seeking. Default seeks
            # land on nearest keyframe which over HTTP can be off by
            # several seconds from the requested position. Mac player
            # learned this the hard way (intermittent "show plays from
            # frame 0" bug — see BUG-block-boundary-tune-in.md and
            # the krevon-apple repo's VideoPlayer.swift). Linux is
            # structurally protected by the post-load `seek absolute`
            # in tuner.py:_play_entry, but with hr-seek=yes the seek
            # lands frame-accurate instead of keyframe-snap.
            hr_seek="yes",
            # Subtitles default OFF. mpv normally auto-selects a sub
            # track on file load if the file has one with the
            # default-track flag set (Blu-ray rips, anime files, many
            # PPV titles) — which made the on-TV experience pop
            # subtitles every time a viewer tuned to a channel with
            # such content. Both `sid=no` (no track selected on file
            # load) and `sub-auto=no` (don't auto-load external
            # sidecars) lock the default. The /player/subtitles/toggle
            # endpoint (bound to the Sofabaton R button) still flips
            # subtitles on within a channel; channel change resets to
            # off since mpv re-applies these defaults per-file.
            sid="no",
            sub_auto="no",
        )
        _log.info("mpv input-ipc-server bound at %s", _MPV_IPC_PATH)

        # Sticky-subs re-application + per-clip sidecar discovery. mpv
        # resets sid=no AND drops external sub-adds on every loadfile
        # (init options reapply per-file). For scheduled-channel
        # content the master streams a single video URL with no
        # adjacent .srt visible to mpv (sub-auto=no), so we must ASK
        # master for matching sidecars (/media/subs) and sub-add them
        # per clip — otherwise the CC button has no track to enable
        # (Hill Street Blues subs were un-toggleable, 2026-05-16).
        def _pick_first_sub_and_apply():
            try:
                tracks = [t for t in (self.mpv.track_list or [])
                          if t.get("type") == "sub"]
                if not tracks:
                    return
                target = None
                # Language-targeted (per-show default / remembered cycle
                # choice): prefer a matching-language track, sidecar
                # (external) first since sidecars are deliberate.
                _lang = sticky_sub_lang()
                aliases = _sub_lang_alias_set(_lang)
                if aliases:
                    for ext_pref in (True, False):
                        for t in tracks:
                            lang = (t.get("lang") or "").lower().strip()
                            if lang in aliases and bool(t.get("external")) == ext_pref:
                                target = t.get("id")
                                break
                        if target is not None:
                            break
                if target is None and (not aliases or sub_user_touched()):
                    # Untagged choice, or the viewer turned CC on and this
                    # clip has nothing in that language: their first sub
                    # track — CC stays on until they turn it off or change
                    # channel (2026-10-10, RWBY on the Mac).
                    target = tracks[0].get("id")
                if target is not None:
                    self.mpv.sid = int(target)
                    _log.debug("sticky subs reapplied sid=%d lang=%s",
                               int(target), _lang or "-")
            except Exception as e:  # noqa: BLE001
                _log.warning("sticky subs reapply failed: %s", e)

        self._reapply_sticky_after_subs = _pick_first_sub_and_apply

        @self.mpv.event_callback("file-loaded")
        def _on_file_loaded(_event):
            try:
                cur = self.mpv.path
            except Exception:
                cur = None
            if cur and isinstance(cur, str) and "/media/stream/" in cur:
                import threading as _th
                _th.Thread(
                    target=self._discover_and_attach_sidecars,
                    args=(cur,), daemon=True,
                ).start()
            elif is_sticky_subs_on():
                _pick_first_sub_and_apply()

        # Repaint-on-new-frame signal → schedule Qt update on GUI
        # thread.
        self.frame_swap_signal.connect(self.update)
        self._auth_secret: Optional[str] = None
        self._auth_on = True

        # OSD defaults — mirror the legacy station_player setup so the
        # channel banner + music-track overlay look identical between
        # the legacy and Qt players. show-text uses these properties.
        # Failures are non-fatal — old mpv builds may not accept all
        # property names; downstream show_text() still works because
        # mpv falls back to its own defaults.
        osd_props = {
            "osd-font": "DejaVu Sans",
            "osd-font-size": 44,
            "osd-color": "#FFFFFF",
            "osd-border-color": "#000000",
            "osd-border-size": 3,
            "osd-margin-x": 60,
            "osd-margin-y": 60,
            "osd-align-x": "right",
            "osd-align-y": "top",
            # Embedded album art on audio files. Without this, music
            # tracks render as a black screen even when the file has
            # cover art in its tags. "embedded-first" prefers
            # embedded art and falls back to mpv's sibling-file scan
            # for cover.jpg / folder.png. (For HTTP-mode tracks
            # without embedded art, the tuner passes cover-art-file=
            # per loadfile pointing at master's /runtime/music_art/
            # URL.)
            "audio-display": "embedded-first",
        }
        for prop, value in osd_props.items():
            try:
                self.mpv[prop] = value
            except Exception as e:
                _log.debug("OSD prop %s=%r set failed: %s", prop, value, e)

    # ------------- public surface -------------

    @Slot(str)
    def play(self, path_or_url: str, start_seconds: float = 0.0,
             audio_lang: Optional[str] = None) -> None:
        """Start playback. Accepts local paths or http(s) URLs.
        For HTTP URLs, ensure ``set_http_auth_secret`` was called
        first if the master enforces auth (it does).

        ``start_seconds`` (optional): begin playback at this offset in
        the file. Passed via libmpv's loadfile ``start=`` option so
        mpv knows from the FIRST byte read where to begin — no
        post-load seek race. Critical for HTTP+AVI: a separate
        post-play seek can land at frame 0 because mpv may not have
        read the AVI index yet when the seek arrives. Seen on a Linux
        player 2026-05-03 — every tune-back to Crime TV started
        at the same spot regardless of computed file_skip.

        ``audio_lang`` (optional): ISO-639 code (e.g. "eng") for the
        show's preferred audio language on multi-audio files. Set as
        mpv's ``alang`` BEFORE loadfile so mpv selects that track
        regardless of which one carries the file's 'default' flag (the
        Delicious-in-Dungeon case: English track present but Japanese
        flagged default). Cleared when None so single-audio / no-
        preference files use the file default.
        """
        _log.info("play: %s (start=%.1fs lang=%s)",
                  path_or_url, start_seconds, audio_lang or "-")
        try:
            self.mpv["alang"] = _alang_list(audio_lang) if audio_lang else ""
        except Exception as e:  # noqa: BLE001
            _log.debug("set alang(%s) raised: %s", audio_lang, e)
        # mpv's `pause` survives loadfile: a TV Shows / PPV episode left
        # paused froze every channel tuned after it on its first frame
        # (a Linux player 2026-10-02 — Oz paused, then nothing played).
        # A newly loaded file always plays.
        try:
            self.mpv.pause = False
        except Exception as e:  # noqa: BLE001
            _log.debug("unpause before load raised: %s", e)
        try:
            # Begin at the right offset from the FIRST byte (no post-load
            # seek race on HTTP+AVI): `start` as this file's own loadfile
            # option. Not the global `start` property — that stays set
            # for every file loaded after it, so the next loop, music or
            # stream channel would begin each of its files at this offset.
            opts = (f"start={start_seconds:.3f}"
                    if (start_seconds and start_seconds > 0) else "")
            self._key_for(path_or_url)
            self._loadfile(path_or_url, "replace", opts)
        except Exception as e:
            _log.error("play(%s, start=%.1fs) raised: %s",
                       path_or_url, start_seconds, e)

    @Slot()
    def stop(self) -> None:
        try:
            self.mpv.command("stop")
        except Exception as e:
            _log.debug("stop() raised: %s", e)

    def set_http_auth_secret(self, secret: Optional[str]) -> None:
        """Wire the X-Krevon-Media-Auth header for master-direct
        streaming. Set BEFORE the first play() of an http:// URL.
        Same wiring as the legacy mpv_compat path."""
        if not secret:
            return
        self._auth_secret = secret
        if not self._auth_on:
            return          # an outside stream is playing; media_auth(True) sends it
        try:
            # `http-header-fields` is a mpv STRING-LIST option; assign it an
            # actual list (one "Name: Value" entry) rather than a bare string.
            # The plain string is tolerated on the older Linux mpv, but a real
            # list is the correct, version-robust way to set a list option.
            self.mpv["http-header-fields"] = [f"X-Krevon-Media-Auth: {secret}"]
            _log.info("http-header-fields set for master-direct streaming")
        except Exception as e:
            _log.warning("setting http-header-fields raised: %s", e)

    def media_auth(self, on: bool) -> None:
        """Send the media key with mpv's HTTP requests (the server's own
        streams) or not (a streaming channel's outside hosts must not get
        the household's key; release review 2026-12-04)."""
        on = bool(on)
        if on == self._auth_on:
            return
        self._auth_on = on
        try:
            self.mpv["http-header-fields"] = (
                [f"X-Krevon-Media-Auth: {self._auth_secret}"]
                if on and self._auth_secret else [])
        except Exception as e:  # noqa: BLE001
            _log.debug("http-header-fields (%s) raised: %s", on, e)

    def _key_for(self, path_or_url: str) -> None:
        """Send the media key with this load only when it comes from this
        TV's own server: never to another host, whatever asked for it
        (release review 2026-12-04)."""
        if not isinstance(path_or_url, str) or not path_or_url.lower().startswith(("http://", "https://")):
            return
        from krevon.media_path import is_master_url
        send = bool(self._auth_on and self._auth_secret and is_master_url(path_or_url))
        try:
            self.mpv["http-header-fields"] = (
                [f"X-Krevon-Media-Auth: {self._auth_secret}"] if send else [])
        except Exception as e:  # noqa: BLE001
            _log.debug("http-header-fields for %s raised: %s", path_or_url, e)

    def _discover_and_attach_sidecars(self, stream_url: str) -> None:
        """Worker thread: ask master's /media/subs for sidecars
        matching the currently-loaded stream URL and sub-add each into
        mpv with the `auto` flag (load but DON'T select — `cached`
        actually selects, which force-showed subs ignoring the
        viewer's default-off setting). Selection is owned solely by
        the sticky/CC state: if sticky-on, pick the first sub; else
        force sid=no so a freshly-added track never auto-displays.
        Best-effort. Runs off the mpv event thread so the HTTP
        round-trip never stalls playback events."""
        try:
            import requests as _rq
            subs_url = stream_url.replace("/media/stream/",
                                          "/media/subs/", 1)
            from krevon.media_path import is_master_url
            if not is_master_url(stream_url):
                return      # only the TV's own server is asked, with the key
            headers = {}
            if self._auth_secret:
                headers["X-Krevon-Media-Auth"] = self._auth_secret
            r = _rq.get(subs_url, headers=headers, timeout=4)
            if r.status_code != 200:
                return
            subs = (r.json() or {}).get("subs") or []
            if not subs:
                return
            from urllib.parse import urlsplit
            sp = urlsplit(stream_url)
            origin = f"{sp.scheme}://{sp.netloc}"
            subs.sort(key=lambda s: s.get("url") or "")
            added = 0
            for s in subs:
                u = s.get("url")
                if not u:
                    continue
                try:
                    self.mpv.command("sub-add", origin + u, "auto")
                    added += 1
                except Exception as e:  # noqa: BLE001
                    _log.debug("sub-add failed for %s: %s", u, e)
            if added:
                _log.info("attached %d sidecar sub(s) for %s",
                          added, stream_url)
            if not added:
                return
            if is_sticky_subs_on():
                fn = getattr(self, "_reapply_sticky_after_subs", None)
                if fn:
                    fn()
            else:
                # Defensive: never let an added track display when the
                # viewer has subs default-off and hasn't toggled CC.
                try:
                    self.mpv.sid = "no"
                except Exception as e:  # noqa: BLE001
                    _log.debug("force sid=no after sub-add raised: %s", e)
        except Exception as e:  # noqa: BLE001
            _log.debug("sidecar discovery failed for %s: %s",
                       stream_url, e)

    def playback_ended(self) -> bool:
        """True when mpv has nothing playing (idle) or the current file
        hit EOF. Used by the tuner to advance to the next plan entry
        early instead of sleeping out the slot — a dead stream / deleted
        file used to mean a black screen for the entry's full remaining
        airtime (2026-06-10 review)."""
        try:
            if bool(self.mpv.idle_active):
                return True
            return bool(self.mpv.eof_reached)
        except Exception:
            return False

    def playlist_pos(self) -> int:
        """Which playlist entry mpv is on (0 first), -1 when none."""
        try:
            pos = self.mpv.playlist_pos
        except Exception:  # noqa: BLE001
            return -1
        return -1 if pos is None else int(pos)

    def send_command(self, *args) -> None:
        """Dispatch a libmpv command (e.g. loadfile, cycle, show-text)."""
        # A file that REPLACES what's playing always plays. mpv's `pause`
        # survives loadfile; play() clears it, but the loop, music and
        # streaming tunes load through here — a paused TV Shows episode
        # left those channels frozen on their first frame, and Play/Pause
        # does nothing there (review 2026-10-03; same bug as 2026-10-02).
        if args and args[0] == "loadfile" and (
                len(args) < 3 or args[2] == "replace"):
            try:
                self.mpv.pause = False
            except Exception as e:  # noqa: BLE001
                _log.debug("unpause before load raised: %s", e)
        try:
            if args and args[0] == "loadfile" and len(args) == 4:
                # loadfile <url> <mode> <options>, the form callers use;
                # _loadfile puts the options where this mpv wants them.
                self._loadfile(args[1], args[2], args[3])
            else:
                self.mpv.command(*args)
        except Exception as e:
            _log.debug("command(%s) raised: %s", args, e)

    # mpv 0.38 put an insertion index before loadfile's per-file options
    # (loadfile <url> <flags> <index> <options>); older mpv, like the
    # Linux players' 0.35, takes the options third. The form is chosen
    # from mpv's version and confirmed on first use: each mpv rejects
    # the other's form, so a wrong guess is retried the other way.
    _loadfile_index_form: Optional[bool] = None

    def _mpv_takes_loadfile_index(self) -> bool:
        # The property, as an attribute: python-mpv's mpv["..."] reads
        # OPTIONS ("options/mpv-version" does not exist), which made this
        # guess wrong on every mpv until 2026-12-03.
        try:
            m = re.search(r"(\d+)\.(\d+)", str(self.mpv.mpv_version or ""))
        except Exception:  # noqa: BLE001
            m = None
        return bool(m) and (int(m.group(1)), int(m.group(2))) >= (0, 38)

    def _loadfile(self, url: str, mode: str, options: str = "") -> None:
        """loadfile with this file's own options (start=, cover-art-file=)."""
        if not options:
            self.mpv.command("loadfile", url, mode)
            return
        forms = {True: ("loadfile", url, mode, "-1", options),
                 False: ("loadfile", url, mode, options)}
        first = self._loadfile_index_form
        if first is None:
            first = self._mpv_takes_loadfile_index()
        try:
            self.mpv.command(*forms[first])
            self._loadfile_index_form = first
        except Exception:  # noqa: BLE001
            self.mpv.command(*forms[not first])
            self._loadfile_index_form = not first

    def set_audio_filter(self, af: str) -> None:
        """Set a persistent libmpv audio-filter chain — used for
        house-wide loudness leveling (loudnorm). Unlike sid/sub-auto
        (file-local defaults mpv re-applies per loadfile), `af` is a
        global property that survives channel changes, so one set holds
        for every subsequent file. Pass "" to clear. No-op safe."""
        try:
            self.mpv["af"] = af
            _log.info("mpv audio filter set: af=%s", af or "(cleared)")
        except Exception as e:  # noqa: BLE001
            _log.warning("set_audio_filter(%r) failed: %s", af, e)

    @Slot(str, int)
    def show_text(self, text: str, duration_ms: int = 3000) -> None:
        """Flash text via mpv's built-in OSD. Used for the channel-
        change banner — same surface the legacy player flashes on
        every tune-in."""
        try:
            self.mpv.command("show-text", text, duration_ms)
        except Exception as e:
            _log.debug("show_text raised: %s", e)

    def set_hwdec(self, mode: str) -> None:
        """libmpv's hardware decoding (main_config `player_hwdec`).
        Takes effect from the next file; mpv falls back to software for
        anything the hardware can't decode."""
        if self.mpv is None or not mode:
            return
        try:
            self.mpv["hwdec"] = mode
            _log.info("hardware decoding: hwdec=%s", mode)
        except Exception as e:  # noqa: BLE001
            _log.warning("hwdec=%r refused by mpv: %s", mode, e)
            return
        # Which way mpv decodes each file: "vaapi" straight to the picture,
        # "vaapi-copy" copied back, "no" in software (a format the GPU can't
        # do). Logged when it changes, for a soak to read (2026-12-04).
        seen = {"last": None}

        def _path(_name, value):
            if value and value != seen["last"]:
                seen["last"] = value
                _log.info("video decoding: %s", "software" if value == "no" else value)
        try:
            self.mpv.observe_property("hwdec-current", _path)
        except Exception as e:  # noqa: BLE001
            _log.info("hwdec-current not watched: %s", e)

    def shutdown(self) -> None:
        """Stop playback at app exit (sound and stream end at once).

        Deliberately NOT mpv.terminate(): Qt's render thread still owns
        the MpvRenderContext then, and libmpv aborts the whole process
        when its handle is destroyed under a live render context —
        SIGABRT + a core dump on every player stop (a Linux player,
        2026-11-23).
        The process leaves through os._exit right after (see
        krevon_player_qt.py), so libmpv is never torn down at all.
        Idempotent — safe to call multiple times."""
        if self.mpv is None:
            return
        try:
            self.mpv.command("stop")
            _log.info("mpv stopped")
        except Exception as e:  # noqa: BLE001
            _log.debug("mpv stop at exit raised: %s", e)

    # ------------- QQuickFramebufferObject hooks -------------

    def createRenderer(self) -> QQuickFramebufferObject.Renderer:
        _log.info("MpvItem.createRenderer() called (scene graph painting the FBO item)")
        return _MpvRenderer(self)
