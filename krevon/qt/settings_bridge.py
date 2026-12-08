"""Qt bridge for the on-TV Settings overlay QML (Linux Qt player).

Same pattern as adult_bridge.py: a GUI-thread QObject exposing Qt
Properties so QML can bind to SettingsState, plus Q_INVOKABLE
methods QML/key-handlers call back into. State pull, not push — a
250ms QTimer polls SettingsState.shared().snapshot() and emits
change signals only when fields differ (the singleton's lock keeps
the API thread + GUI thread reads safe).

L1 surfaces just `visible` (overlay shell). The L2 nav fields
(selectedIndex / focusZone / contentIndex / activateTick) are
already polled + exposed so the QML can start binding them when L2
lands — no bridge change needed then.

Instantiate from krevon_player_qt.py after the QML engine is up and
set as the `settingsBridge` context property.
"""
from __future__ import annotations

import logging
import threading

from PySide6.QtCore import QObject, Property, Signal, Slot, QTimer

from krevon.qt.server_notice import ServerNotice
from krevon.qt.settings_state import SettingsState
from krevon.qt import platform_compat

_log = logging.getLogger("Krevon.qt.settings_bridge")

# Emulator Cores (L3c). Same systems/cores as tuner._EMU_CORE_FOR_
# SYSTEM (kept aligned so a core installed here is the one the tuner
# loads). Downloaded from the official libretro buildbot into the
# per-user RetroArch cores dir — no apt/sudo, mirroring the Mac
# CoreInstaller which fetches the same buildbot artifacts. Each:
# (soname, display).
# Decision 2026-11-28: games are an optional add-on, and their cores stay
# something the user installs from the libretro project — Krevon neither
# ships nor hosts them. Picodrive's licence allows non-commercial use
# only, and the label says so.
_CORES = [
    ("nestopia_libretro.so",                    "Nestopia (NES)"),
    ("bsnes_mercury_performance_libretro.so",   "bsnes Mercury (SNES)"),
    ("picodrive_libretro.so",                   "Picodrive (Genesis / Mega Drive) — non-commercial licence"),
    ("mgba_libretro.so",                        "mGBA (Game Boy Advance)"),
    ("gambatte_libretro.so",                    "Gambatte (Game Boy / Color)"),
    ("mupen64plus_next_libretro.so",            "Mupen64Plus-Next (Nintendo 64)"),
    ("pcsx_rearmed_libretro.so",                "PCSX ReARMed (PlayStation)"),
]
# Per-platform buildbot 'latest' URL (linux/x86_64 on Linux, windows/x86_64
# on Windows). See krevon/qt/platform_compat.
_CORE_BUILDBOT = platform_compat.libretro_buildbot_url()


class SettingsBridge(QObject):
    visibleChanged        = Signal()
    noticeChanged         = Signal()
    selectedIndexChanged  = Signal()
    focusZoneChanged      = Signal()
    contentIndexChanged   = Signal()
    activateTickChanged   = Signal()
    sectionRowsChanged    = Signal()
    # L3a-2 Part B: channel-lock keypad gate
    pinEntryActiveChanged   = Signal()
    pinModeChanged          = Signal()
    keypadIndexChanged      = Signal()
    pinBufferLenChanged     = Signal()
    pinErrorChanged         = Signal()
    channelsUnlockedChanged = Signal()
    channelLockRequiredChanged = Signal()
    # L3b-2: on-screen QWERTY keyboard
    kbActiveChanged = Signal()
    kbTitleChanged  = Signal()
    kbBufferChanged = Signal()
    kbRowChanged    = Signal()
    kbColChanged    = Signal()
    kbShiftChanged  = Signal()
    kbKeysChanged   = Signal()
    kbErrorChanged  = Signal()
    # Private: SettingsState.notify_changed() fires this on every key
    # action → _tick runs immediately (queued onto this GUI thread),
    # so nav/typing redraw on the keystroke, not on the next poll.
    _wakeRequested  = Signal()

    def __init__(self, parent: QObject = None) -> None:
        super().__init__(parent)
        self._visible = False
        self._selected_index = 0
        self._focus_zone = "rail"
        self._content_index = 0
        self._activate_tick = 0
        self._pin_entry_active = False
        self._pin_mode = ""
        self._keypad_index = 0
        self._pin_buffer_len = 0
        self._pin_error = False
        self._channels_unlocked = False
        self._channel_lock_required = False
        self._kb_active = False
        self._kb_title = ""
        self._kb_buffer = ""
        self._kb_row = 0
        self._kb_col = 0
        self._kb_shift = False
        self._kb_keys = []
        self._kb_wide = []
        self._kb_error = ""
        self._kb_commit_tick = 0
        # L4 Bluetooth (bluetoothctl). Scanner runs only while the
        # Bluetooth section is selected.
        self._bt_lock = threading.Lock()
        self._bt_running = False
        self._bt_stop = None             # threading.Event when scanning
        self._bt_dirty = False
        self._bt_devices: list = []      # [(mac, name, paired, connected)]
        self._bt_op: dict = {}           # mac → "pairing"/"removing"/"failed:…"
        # L3c emulator core installs (soname → "installing"/"failed:…")
        self._core_state: dict = {}
        self._cores_lock = threading.Lock()
        self._cores_dirty = False
        # "Sync now" (This Player) — pull DB+confs from master so
        # freshly-added media shows up without waiting for the hourly
        # sync. Mirrors the Mac on-TV Settings "Sync now" row.
        self._sync_lock = threading.Lock()
        self._sync_busy = False
        self._sync_msg = None            # None = idle; else status text
        self._sync_dirty = False
        # Software Update (krevon/player_update.py): "Check now" runs off
        # the GUI thread; its result and "Update now" leave a message.
        self._upd_lock = threading.Lock()
        self._upd_busy = False
        self._upd_msg = None
        self._upd_dirty = False
        # L3b-3 Bonjour server picker
        self._sp_active = False
        self._sp_lock = threading.Lock()
        self._sp_scanning = False
        self._sp_dirty = False           # results changed → rebuild
        self._sp_results: list = []      # [(display, url), ...]
        # L3: rows for the currently-selected section. Each entry:
        # {"title": str, "status": str}. Recomputed in _tick when
        # the selected section changes. L3a-1 implements Diagnostics
        # (read-only); other sections return [] until their chunk.
        self._section_rows: list = []
        self._section_rows_key = None   # (selected_index,) we last built
        self._git_sha = self._read_git_sha()

        self._timer = QTimer(self)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

        # Event-driven refresh. The tuner calls SettingsState.notify_changed()
        # after every d-pad/OK/Back, which emits _wakeRequested → _tick runs
        # immediately. AutoConnection makes this a direct call when emitted on
        # the GUI thread, or a queued (thread-safe) one from the input thread;
        # either way _tick runs on this thread. The 250ms timer above stays as
        # the backstop for async state (Bluetooth scan, sync, audio sinks).
        self._wakeRequested.connect(self._tick)
        SettingsState.shared().set_change_listener(self._wakeRequested.emit)
        # The "your server has an update" card (krevon/qt/server_notice.py)
        # wakes the same tick when the tuner shows, hides or dismisses it.
        self._notice = ServerNotice.shared().snapshot()
        ServerNotice.shared().set_wake(self._wakeRequested.emit)

    @staticmethod
    def _read_git_sha() -> str:
        """Short commit of the deployed tree (krevon/build_id.py; the
        Linux player is git-deployed). One-shot at bridge init."""
        try:
            from krevon.build_id import current_build
            return current_build() or "unknown"
        except Exception:
            return "unknown"

    # confs/main_config.json is relative to the player's CWD (~/Krevon
    # — install/update.sh runs there), the
    # same path StationManager uses.
    MAIN_CONFIG_PATH = "confs/main_config.json"

    @classmethod
    def _read_main_config(cls) -> dict:
        import json
        try:
            with open(cls.MAIN_CONFIG_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except FileNotFoundError:
            return {}
        except Exception as e:  # noqa: BLE001
            _log.warning("main_config read failed: %s", e)
            return {}

    @classmethod
    def _write_main_config_key(cls, key: str, value) -> None:
        """Read-modify-write a single key with an atomic replace so a
        crash mid-write can't corrupt main_config.json. Other keys are
        preserved verbatim."""
        import json
        import os
        import tempfile
        data = cls._read_main_config()
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
        d = os.path.dirname(cls.MAIN_CONFIG_PATH) or "."
        fd, tmp = tempfile.mkstemp(prefix=".main_config.", dir=d)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True)
            os.chmod(tmp, 0o644)   # mkstemp makes 0600
            os.replace(tmp, cls.MAIN_CONFIG_PATH)
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:  # noqa: BLE001
                pass
            raise

    # ----- L4: Bluetooth via bluetoothctl (no sudo; polkit) --------

    @staticmethod
    def _btctl(*args, timeout=8):
        import subprocess
        return subprocess.run(["bluetoothctl", *args],
                               capture_output=True, text=True,
                               timeout=timeout)

    @classmethod
    def _bt_list(cls) -> list:
        """(mac, name, paired, connected) for every known device."""
        def macs(sub):
            try:
                out = cls._btctl("devices", sub, timeout=6).stdout
            except Exception:
                out = ""
            s = set()
            for ln in out.splitlines():
                p = ln.split(" ", 2)
                if len(p) >= 2 and p[0] == "Device":
                    s.add(p[1])
            return s
        try:
            allout = cls._btctl("devices", timeout=6).stdout
        except Exception as e:  # noqa: BLE001
            _log.warning("bluetoothctl devices failed: %s", e)
            allout = ""
        paired = macs("Paired")
        connected = macs("Connected")
        import re
        mac_re = re.compile(r"^[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")
        devs = []
        for ln in allout.splitlines():
            p = ln.split(" ", 2)
            if len(p) < 2 or p[0] != "Device":
                continue
            mac = p[1]
            name = (p[2].strip() if len(p) > 2 else "")
            is_paired = mac in paired
            is_conn = mac in connected
            # bluez caches every BLE advertiser it has ever heard;
            # the unnamed ones come back as the MAC (":" or "-").
            # That's the flood seen in testing — drop nameless devices
            # unless they're already paired/connected (keep those
            # so a known device with a quirky name never vanishes).
            unnamed = (not name
                       or mac_re.match(name)
                       or name.replace("-", ":").upper() == mac.upper())
            if unnamed and not (is_paired or is_conn):
                continue
            devs.append((mac, name or mac, is_paired, is_conn))
        devs.sort(key=lambda d: (not d[2], d[1].lower()))
        return devs

    def _bt_scan_loop(self, stop) -> None:
        """Power on, then repeatedly time-boxed-scan + refresh the
        device cache until the section is left."""
        try:
            self._btctl("power", "on", timeout=5)
        except Exception:
            pass
        while not stop.is_set():
            try:
                self._btctl("--timeout", "6", "scan", "on", timeout=10)
            except Exception as e:  # noqa: BLE001
                _log.debug("bt scan cycle: %s", e)
            devs = self._bt_list()
            with self._bt_lock:
                self._bt_devices = devs
                self._bt_dirty = True
            stop.wait(1.0)

    def _bt_start(self) -> None:
        with self._bt_lock:
            if self._bt_running:
                return
            self._bt_running = True
            self._bt_stop = threading.Event()
            stop = self._bt_stop
        threading.Thread(target=self._bt_scan_loop,
                         args=(stop,), daemon=True).start()

    def _bt_stop_scan(self) -> None:
        with self._bt_lock:
            if self._bt_stop is not None:
                self._bt_stop.set()
            self._bt_running = False
        try:
            self._btctl("scan", "off", timeout=4)
        except Exception:
            pass

    def _bt_do(self, mac: str, forget: bool) -> None:
        """Thread target: pair+trust+connect, or remove."""
        try:
            if forget:
                self._btctl("remove", mac, timeout=12)
            else:
                r = self._btctl("pair", mac, timeout=25)
                # trust + connect so controllers/speakers stick across
                # reboots and come back automatically.
                self._btctl("trust", mac, timeout=6)
                self._btctl("connect", mac, timeout=20)
                low = (r.stdout + r.stderr).lower()
                if "fail" in low and "successful" not in low:
                    with self._bt_lock:
                        self._bt_op[mac] = "failed:pair refused"
                        self._bt_dirty = True
                    return
            with self._bt_lock:
                self._bt_op.pop(mac, None)
                self._bt_devices = self._bt_list()
                self._bt_dirty = True
        except Exception as e:  # noqa: BLE001
            _log.warning("bt op (%s) failed: %s", mac, e)
            with self._bt_lock:
                self._bt_op[mac] = f"failed:{e}"
                self._bt_dirty = True

    def _bt_action(self, mac: str, forget: bool) -> None:
        with self._bt_lock:
            if self._bt_op.get(mac) in ("pairing", "removing"):
                return
            self._bt_op[mac] = "removing" if forget else "pairing"
            self._bt_dirty = True
        threading.Thread(target=self._bt_do,
                         args=(mac, forget), daemon=True).start()

    # ----- L3c: emulator core install (buildbot, no sudo) ----------

    @staticmethod
    def _core_search_dirs() -> list:
        """Same dirs tuner._EMU_CORE_SEARCH_DIRS resolves from, so a core
        installed here is found by the tuner. Both go through
        platform_compat to guarantee they agree (per-OS)."""
        return platform_compat.libretro_core_search_dirs()

    @staticmethod
    def _core_install_dir() -> str:
        return platform_compat.libretro_cores_dir()

    @classmethod
    def _core_installed(cls, soname: str) -> bool:
        import os
        # `soname` is the canonical .so identifier; the on-disk file uses
        # this platform's extension (.dll on Windows).
        core_file = platform_compat.libretro_core_filename(soname)
        return any(os.path.isfile(os.path.join(d, core_file))
                   for d in cls._core_search_dirs())

    def _install_core(self, soname: str) -> None:
        """Thread target: download the core zip from the libretro buildbot
        and extract the platform core file (.so on Linux, .dll on Windows)
        into the per-user cores dir already on the tuner's search path — no
        apt/sudo. `soname` stays the canonical .so identifier for state."""
        import io
        import os
        import zipfile
        import urllib.request
        try:
            core_file = platform_compat.libretro_core_filename(soname)
            url = _CORE_BUILDBOT + core_file + ".zip"
            req = urllib.request.Request(
                url, headers={"User-Agent": "Krevon-Player"})
            with urllib.request.urlopen(req, timeout=60) as r:
                blob = r.read()
            dest_dir = self._core_install_dir()
            os.makedirs(dest_dir, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(blob)) as z:
                member = next((n for n in z.namelist()
                               if n.endswith(core_file)), None)
                if member is None:
                    member = next((n for n in z.namelist()
                                   if n.endswith(platform_compat.SHLIB_EXT)), None)
                if member is None:
                    raise RuntimeError("no core lib inside the buildbot zip")
                data = z.read(member)
            tmp = os.path.join(dest_dir, core_file + ".part")
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, os.path.join(dest_dir, core_file))
            with self._cores_lock:
                self._core_state.pop(soname, None)
                self._cores_dirty = True
        except Exception as e:  # noqa: BLE001
            _log.warning("core install %s failed: %s", soname, e)
            # Say what a person can act on: the cores come from the
            # libretro project's server, which Krevon does not control.
            import urllib.error
            if isinstance(e, urllib.error.HTTPError) and e.code == 404:
                why = ("libretro no longer offers this core at the "
                       "address Krevon knows — see Troubleshooting → Games")
            elif isinstance(e, (urllib.error.URLError, TimeoutError, OSError)):
                why = "could not reach the libretro download server — try again later"
            else:
                why = str(e)
            with self._cores_lock:
                self._core_state[soname] = f"failed:{why}"
                self._cores_dirty = True

    def _start_core_install(self, soname: str) -> None:
        with self._cores_lock:
            if self._core_state.get(soname) == "installing":
                return
            self._core_state[soname] = "installing"
            self._cores_dirty = True
        threading.Thread(target=self._install_core,
                         args=(soname,), daemon=True).start()

    # ----- "Sync now" (This Player) -----------------------------------

    def _run_sync(self) -> None:
        """Thread target: POST the player's own
        /system/sync-from-master so a freshly-added artist/album
        appears on the music channel without the hourly wait. The
        sync endpoint lives in the SEPARATE FastAPI process, so we
        hit it over localhost HTTP (same as the Mac MasterSync)."""
        import json
        import urllib.error
        import urllib.request
        try:
            from krevon import listen_port
            port = listen_port.of_settings(self._read_main_config())
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/system/sync-from-master",
                method="POST", headers={"User-Agent": "Krevon-Player"})
            with urllib.request.urlopen(req, timeout=120) as r:
                json.loads(r.read() or b"{}")
            msg = "Synced just now — re-open the channel to see new media"
        except urllib.error.HTTPError as e:
            # 409: a sync is already running (the one that starts when the
            # server approves this TV, or the hourly one) and covers this
            # press; 429: one finished seconds ago. Neither is a failure
            # (2026-11-30: the screen said "HTTP Error 409: Conflict").
            if e.code == 409:
                _log.info("sync now: a sync is already running")
                msg = "A sync is already running — it finishes by itself"
            elif e.code == 429:
                _log.info("sync now: synced moments ago")
                msg = "Synced moments ago — try again in a few seconds"
            else:
                detail = ""
                try:
                    detail = json.loads(e.read() or b"{}").get("detail") or ""
                except Exception:  # noqa: BLE001
                    pass
                _log.warning("sync-from-master failed: HTTP %s %s", e.code, detail)
                msg = f"Sync failed: {detail or f'HTTP {e.code}'}"
        except Exception as e:  # noqa: BLE001
            _log.warning("sync-from-master failed: %s", e)
            msg = f"Sync failed: {e}"
        with self._sync_lock:
            self._sync_busy = False
            self._sync_msg = msg
            self._sync_dirty = True

    def _start_sync(self) -> None:
        with self._sync_lock:
            if self._sync_busy:
                return
            self._sync_busy = True
            self._sync_msg = "Syncing…"
            self._sync_dirty = True
        threading.Thread(target=self._run_sync, daemon=True).start()

    # ----- L3b-3: Bonjour discovery (avahi-browse, no pip dep) -----

    @staticmethod
    def _avahi_unescape(s: str) -> str:
        """avahi -p escapes: \\NNN (decimal) + \\\\ . Decode them."""
        import re
        s = s.replace("\\\\", "\\")
        return re.sub(r"\\(\d{3})", lambda m: chr(int(m.group(1))), s)

    def _avahi_scan(self) -> None:
        """Thread target: time-boxed `avahi-browse` for the Krevon
        service, parse resolved IPv4 rows → (display, url)."""
        import shutil
        import subprocess
        results = []
        if shutil.which("avahi-browse") is None:
            # Windows (and a Linux box without avahi): the zeroconf
            # package, as the setup wizard's Browse does (2026-12-03: the
            # Windows picker said "avahi-browse not installed").
            from krevon import server_discovery
            if not server_discovery.available():
                found = None                 # sentinel: no Bonjour
            else:
                found = []
                try:
                    for srv in server_discovery.browse(4.0):
                        # Same rule as the avahi rows below: a master or
                        # standalone, or an old master with no role.
                        if srv["role"] and srv["role"] not in ("master", "standalone"):
                            continue
                        label = srv["name"] or srv["ip"]
                        if srv["role"]:
                            label += f"  ({srv['role']})"
                        found.append((label, srv["url"]))
                except Exception as e:  # noqa: BLE001
                    _log.info("server search failed: %s", e)
            with self._sp_lock:
                self._sp_results = found
                self._sp_scanning = False
                self._sp_dirty = True
            return
        try:
            out = subprocess.run(
                ["avahi-browse", "-rtp", "_krevon._tcp"],
                capture_output=True, text=True, timeout=8).stdout
            import re
            seen = set()
            for line in out.splitlines():
                if not line.startswith("="):
                    continue
                f = line.split(";")
                if len(f) < 9:
                    continue
                name = self._avahi_unescape(f[3])
                addr, port = f[7].strip(), f[8].strip()
                if not addr or not port or ":" in addr:
                    continue  # skip IPv6 — need http://ip:port
                # TXT is everything after the port field. Only the
                # master/standalone advertises a server we can point
                # at; players advertise role=player on the SAME
                # service type, so exclude them. Missing role =
                # old master → include (mirrors the server-side
                # setup-discover fallback in krevon/server/server.py).
                txt = ";".join(f[9:])
                m = re.search(r'"role=([^"]*)"', txt)
                role = (m.group(1).strip().lower() if m else "")
                if role and role not in ("master", "standalone"):
                    continue
                url = f"http://{addr}:{port}"
                if url in seen:
                    continue
                seen.add(url)
                label = name or addr
                if role in ("master", "standalone"):
                    label += f"  ({role})"
                results.append((label, url))
        except Exception as e:  # noqa: BLE001
            _log.warning("avahi-browse failed: %s", e)
        results.sort(key=lambda r: r[0].lower())
        with self._sp_lock:
            self._sp_results = results
            self._sp_scanning = False
            self._sp_dirty = True

    def _start_bonjour_scan(self) -> None:
        with self._sp_lock:
            if self._sp_scanning:
                return
            self._sp_scanning = True
            self._sp_results = []
            self._sp_dirty = True
        threading.Thread(target=self._avahi_scan, daemon=True).start()

    @staticmethod
    def _pactl_sinks():
        """(sinks, default_sink). sinks = [(name, description), ...]
        or None if pactl is unavailable. One-shot — only called when
        the Playback section is (re)built, never in the 250ms poll."""
        import shutil
        import subprocess
        if shutil.which("pactl") is None:
            return None, ""
        try:
            default = subprocess.run(
                ["pactl", "get-default-sink"],
                capture_output=True, text=True, timeout=4
            ).stdout.strip()
        except Exception:
            default = ""
        sinks = []
        try:
            out = subprocess.run(
                ["pactl", "list", "sinks"],
                capture_output=True, text=True, timeout=5).stdout
            name, desc = None, None
            for line in out.splitlines():
                s = line.strip()
                if s.startswith("Name:"):
                    if name is not None:
                        sinks.append((name, desc or name))
                    name = s.split("Name:", 1)[1].strip()
                    desc = None
                elif s.startswith("Description:") and name is not None:
                    desc = s.split("Description:", 1)[1].strip()
            if name is not None:
                sinks.append((name, desc or name))
        except Exception as e:  # noqa: BLE001
            _log.warning("pactl list sinks failed: %s", e)
        return sinks, default

    @staticmethod
    def _pactl_set_default_sink(name: str) -> None:
        """Set the default sink AND move every live stream onto it so
        the change takes effect for the playing channel immediately
        (otherwise mpv stays on the old sink until the next file)."""
        import subprocess
        try:
            subprocess.run(["pactl", "set-default-sink", name],
                           capture_output=True, text=True, timeout=4)
            ids = subprocess.run(
                ["pactl", "list", "short", "sink-inputs"],
                capture_output=True, text=True, timeout=4).stdout
            for ln in ids.splitlines():
                sid = ln.split("\t", 1)[0].strip()
                if sid:
                    subprocess.run(
                        ["pactl", "move-sink-input", sid, name],
                        capture_output=True, text=True, timeout=4)
        except Exception as e:  # noqa: BLE001
            _log.warning("pactl set-default-sink failed: %s", e)

    def _launch_at_login_row(self) -> dict:
        """A real switch on the installed Windows player (the Run entry,
        krevon/qt/windows_autostart.py); elsewhere still the placeholder:
        on Linux it is a guarded systemd --user enable, which waits."""
        from krevon.qt import windows_autostart
        if windows_autostart.available():
            on = windows_autostart.enabled()
            return {"title": "Launch at login",
                    "status": ("On — the player starts when you sign in to Windows (OK to turn off)"
                               if on else "Off — start the player yourself (OK to turn on)"),
                    "actionable": True, "key": "login:toggle"}
        return {"title": "Launch at login",
                "status": "Coming later — start this player automatically at boot",
                "actionable": False, "key": ""}

    def _build_section_rows(self, idx: int) -> list:
        """Rows for section `idx`. Index order matches Player.qml's
        sectionNames + settings_state's 8-section model:
        0 This Player, 1 Channels, 2 Playback, 3 Bluetooth,
        4 Emulator Cores, 5 Remote, 6 Diagnostics,
        7 Software Update (disabled placeholder).

        Each row: {title, status, actionable(bool), key(str)}.
        `actionable` rows are d-pad-focusable in the content zone;
        OK fires _activate_row(section, key). `key` identifies the
        row for the action (e.g. the channel number for Channels).
        L3a: This Player (0), Channels (1, actionable + PIN gate),
        Remote (5), Diagnostics (6) — all but Channels read-only.
        """
        if idx == 0:  # This Player — name/server editable via the
                      # on-screen QWERTY keyboard (L3b-2).
            import socket
            from krevon import net_addresses
            try:
                host = socket.gethostname() or "(unknown)"
            except Exception:
                host = "(unknown)"
            cfg = self._read_main_config()
            name = (cfg.get("bonjour_name") or "").strip()
            master = (cfg.get("master_url") or "").strip()
            # Bonjour server picker submode (L3b-3): rendered AS the
            # content list so rail/content d-pad nav is unchanged.
            if self._sp_active:
                with self._sp_lock:
                    scanning = self._sp_scanning
                    found = self._sp_results
                rows = [{"title": "Choose a server",
                         "status": (f"Currently: {master}" if master
                                    else "No server set"),
                         "actionable": False, "key": ""}]
                if found is None:
                    rows.append({"title": "Can't search the network",
                                 "status": "Use Type address manually",
                                 "actionable": False, "key": ""})
                elif scanning:
                    rows.append({"title": "Scanning…",
                                 "status": "Looking for Krevon servers "
                                           "on the network",
                                 "actionable": False, "key": ""})
                elif not found:
                    rows.append({"title": "No servers found",
                                 "status": "Rescan, or type the address",
                                 "actionable": False, "key": ""})
                else:
                    for disp, url in found:
                        rows.append({
                            "title": disp,
                            "status": (url + ("  ·  current"
                                       if url == master else "")),
                            "actionable": True, "key": f"srv:{url}"})
                rows.append({"title": "Type address manually",
                             "status": "Open the on-screen keyboard",
                             "actionable": True, "key": "server:manual"})
                rows.append({"title": "Rescan",
                             "status": "Search the network again",
                             "actionable": True, "key": "server:rescan"})
                rows.append({"title": "Cancel",
                             "status": "Keep the current server",
                             "actionable": True, "key": "server:cancel"})
                return rows
            # The media secret is refreshed in the SEPARATE FastAPI
            # process, so the GUI process's in-memory
            # server_conf['cached_media_secret'] is empty even when
            # linked. The cross-process source of truth is the
            # persisted runtime/media_secret.txt (same separate-
            # process trap as the settings/disabled-channel state).
            try:
                from krevon.media_secret_refresh import _load_cached
                _bound_url, _secret = _load_cached()
                linked = bool(_secret)
            except Exception:
                linked = False
            return [
                {"title": "Player name",
                 "status": (f"{name}  ·  OK to edit" if name
                            else f"{host} (hostname)  ·  OK to set a name"),
                 "actionable": True, "key": "edit:player_name"},
                {"title": "Server",
                 "status": ((master or "Bonjour auto-discovery")
                            + "  ·  OK to change  ·  restart to apply"),
                 "actionable": True, "key": "server:open"},
                # Sync now sits right under Server — you sync FROM the
                # server, so they read as a pair (unified with the Mac).
                {"title": "Sync now",
                 "status": (self._sync_msg or "Pull latest channels + "
                            "music + assets from master"),
                 "actionable": not self._sync_busy, "key": "sync:now"},
                {"title": "Media auth",
                 "status": ("Linked to server" if linked
                            else "Not linked — run setup or sync"),
                 "actionable": False, "key": ""},
                # Where to reach this player: the local network, and
                # Tailscale when it's up (2026-12-07; same row on the
                # Mac, Apple TV and iPhone).
                {"title": "Address",
                 "status": net_addresses.describe(),
                 "actionable": False, "key": ""},
                # Disabled "coming later" rows (rule: show the
                # slot, don't fake the control). Kiosk = the deferred
                # boot-without-desktop session work; Launch-at-login =
                # a guarded systemd --user enable toggle (a live toggle
                # could strand a kiosk TV's auto-start, so it waits).
                {"title": "Kiosk mode",
                 "status": "Coming later — boot straight to the player, "
                           "no desktop",
                 "actionable": False, "key": ""},
                self._launch_at_login_row(),
            ]
        if idx == 5:  # Remote — Sofabaton U2 bridge status (read-only)
            import subprocess
            unit = "sofabaton-u2-bridge"
            try:
                r = subprocess.run(
                    ["systemctl", "--user", "is-active", unit],
                    capture_output=True, text=True, timeout=3)
                state = (r.stdout or r.stderr or "").strip()
            except Exception as e:  # noqa: BLE001
                state = f"unknown ({e})"
            if state == "active":
                bridge_status = "Running"
            elif state in ("inactive", "failed", "activating"):
                bridge_status = (f"Installed but {state} — "
                                 "`systemctl --user restart "
                                 f"{unit}`")
            else:
                bridge_status = ("Not installed on this player "
                                 "(not all boxes have a U2)")
            return [
                {"title": "Sofabaton U2 bridge",
                 "status": bridge_status,
                 "actionable": False, "key": ""},
                {"title": "Menu button",
                 "status": "Sends 'c' → opens this Settings overlay",
                 "actionable": False, "key": ""},
                {"title": "Re-stage / restart",
                 "status": "Restart-from-here arrives in a later chunk; "
                           "SSH `systemctl --user restart "
                           f"{unit}` for now",
                 "actionable": False, "key": ""},
            ]
        if idx == 2:  # Playback — subtitle default + audio output
            from krevon import player_settings_store
            rows = []
            try:
                subs_on = player_settings_store.get_subtitles_default_on()
            except Exception:
                subs_on = False
            rows.append({
                "title": "Subtitles default",
                "status": ("On — every channel starts with subtitles "
                           "(OK to turn off)" if subs_on
                           else "Off — subtitles start hidden "
                                "(OK to turn on)"),
                "actionable": True, "key": "subs:toggle",
            })
            sinks, default_sink = self._pactl_sinks()
            if sinks is None:
                rows.append({"title": "Audio output",
                             "status": "pactl not available on this box",
                             "actionable": False, "key": ""})
            elif not sinks:
                rows.append({"title": "Audio output",
                             "status": "No PulseAudio/PipeWire sinks found",
                             "actionable": False, "key": ""})
            else:
                for name, desc in sinks:
                    is_def = (name == default_sink)
                    rows.append({
                        "title": desc or name,
                        "status": ("Current output"
                                   if is_def
                                   else "OK to switch output here"),
                        "actionable": True,
                        "key": f"sink:{name}",
                    })
            return rows
        if idx == 1:  # Channels — per-box show/hide (actionable)
            try:
                from krevon.station_manager import StationManager
                from krevon import player_settings_store
                pin_set = bool(player_settings_store.get_channel_lock_pin())
                # Locked + not yet unlocked this session → no rows;
                # the QML renders the keypad instead (Part B).
                if pin_set and not self._channels_unlocked:
                    return []
                disabled = set(player_settings_store.get_disabled_channels())
                # First row: manage the channel-lock PIN itself.
                rows = [{
                    "title": "Set / Change channel-lock PIN",
                    "status": ("PIN set — OK to change or clear it"
                               if pin_set
                               else "No PIN — OK to set one"),
                    "actionable": True,
                    "key": "__setpin__",
                }]
                for st in StationManager().stations:
                    if st.get("hidden"):
                        continue  # master-side hidden — not a per-box choice
                    ch = st.get("channel_number")
                    name = st.get("network_name", "?")
                    is_hidden = ch in disabled
                    rows.append({
                        "title": f"{ch} — {name}",
                        "status": ("Hidden on this player — OK to show"
                                   if is_hidden
                                   else "Visible — OK to hide"),
                        "actionable": True,
                        "key": str(ch),
                    })
                if len(rows) == 1:  # only the PIN row — no channels
                    rows.append({"title": "No channels yet",
                                 "status": "Sync from the server first",
                                 "actionable": False, "key": ""})
                return rows
            except Exception as e:  # noqa: BLE001
                _log.warning("Channels rows build failed: %s", e)
                return [{"title": "Couldn't load channels",
                         "status": str(e), "actionable": False, "key": ""}]
        if idx == 3:  # Bluetooth — scan + pair via bluetoothctl
            import shutil
            if shutil.which("bluetoothctl") is None:
                return [{"title": "Bluetooth unavailable",
                         "status": "bluetoothctl not installed on "
                                   "this player",
                         "actionable": False, "key": ""}]
            with self._bt_lock:
                devs = list(self._bt_devices)
                ops = dict(self._bt_op)
                scanning = self._bt_running
            rows = [{
                "title": "Scanning for devices…" if scanning
                         else "Bluetooth",
                "status": "Controllers, speakers, keyboards — "
                          "OK on a device to pair/forget",
                "actionable": False, "key": ""}]
            for mac, name, paired, connected in devs:
                op = ops.get(mac)
                if op == "pairing":
                    status, act = "Pairing…", False
                elif op == "removing":
                    status, act = "Forgetting…", False
                elif isinstance(op, str) and op.startswith("failed:"):
                    status = "Failed: " + op[len("failed:"):] \
                             + " — OK to retry"
                    act = True
                elif paired:
                    status = ("Connected · Paired — OK to forget"
                              if connected
                              else "Paired — OK to forget")
                    act = True
                else:
                    status, act = "OK to pair", True
                rows.append({
                    "title": name, "status": status,
                    "actionable": act,
                    "key": (f"bt:forget:{mac}" if paired
                            else f"bt:pair:{mac}")})
            if len(rows) == 1:
                rows.append({"title": "No devices found yet",
                             "status": "Put the device in pairing "
                                       "mode and wait a few seconds",
                             "actionable": False, "key": ""})
            return rows
        if idx == 4:  # Emulator Cores — install from the buildbot
            with self._cores_lock:
                st = dict(self._core_state)
            rows = []
            for soname, disp in _CORES:
                s = st.get(soname)
                if s == "installing":
                    status, actionable = "Installing…", False
                elif isinstance(s, str) and s.startswith("failed:"):
                    status = "Install failed: " + s[len("failed:"):]
                    actionable = True
                elif self._core_installed(soname):
                    status = "Installed — OK to reinstall"
                    actionable = True
                else:
                    status = "Not installed — OK to install"
                    actionable = True
                rows.append({"title": disp, "status": status,
                             "actionable": actionable,
                             "key": f"core:{soname}"})
            return rows
        if idx == 6:  # Diagnostics — read-only health (unified w/ Mac)
            try:
                from krevon.station_manager import StationManager
                master = (StationManager().server_conf.get("master_url")
                          or "").strip() or "(not configured)"
            except Exception:
                master = "(unavailable)"
            return [
                {"title": "Master server", "status": master,
                 "actionable": False, "key": ""},
                {"title": "Last sync",
                 "status": (self._sync_msg or "Not synced this session"),
                 "actionable": False, "key": ""},
                {"title": "App version", "status": self._git_sha,
                 "actionable": False, "key": ""},
            ]
        if idx == 7:  # Software Update
            return self._software_update_rows()
        return []

    def _software_update_rows(self) -> list:
        """A Linux TV updates itself to its server's version: at night by
        itself, or with Update now (krevon/player_update.py, 2026-11-30)."""
        from krevon import __version__, player_update
        try:
            from krevon import windows_update
        except ImportError:
            windows_update = None
        if windows_update is not None and windows_update.applies():
            return self._windows_update_rows(windows_update, player_update)
        installed = {"title": "Installed version",
                     "status": f"Krevon {__version__} · build {self._git_sha}",
                     "actionable": False, "key": ""}
        if not player_update.applies():
            return [installed,
                    {"title": "Software updates",
                     "status": "Run install/update.sh on this box to update",
                     "actionable": False, "key": ""}] + self._server_update_rows()
        st = player_update.status()
        if st.get("checked"):
            server = f"Krevon {st.get('server_version') or '?'} · build {st.get('server_build') or '?'}"
        else:
            server = "Not checked yet"
        rows = [installed,
                {"title": "Your server", "status": server, "actionable": False, "key": ""}]
        with self._upd_lock:
            busy, msg = self._upd_busy, self._upd_msg
        if st.get("available") and not busy:
            rows.append({"title": "Update now",
                         "status": msg or f"Update to {st.get('describe')} — Krevon restarts (OK)",
                         "actionable": True, "key": "update:now"})
        else:
            rows.append({"title": "Updates",
                         "status": msg or (str(st.get("describe") or "").capitalize()
                                           or "Not checked yet"),
                         "actionable": False, "key": ""})
        rows.append({"title": "Check now",
                     "status": "Checking…" if busy else "Ask the server for its version (OK)",
                     "actionable": not busy, "key": "update:check"})
        auto = player_update.auto_enabled()
        rows.append({"title": "Update automatically at night",
                     "status": ("On — between 3 and 5 AM, while the TV runs (OK to turn off)"
                                if auto else "Off — only Update now (OK to turn on)"),
                     "actionable": True, "key": "update:auto"})
        return rows + self._server_update_rows()

    def _server_update_rows(self) -> list:
        """The server's own update, which only its owner can install
        (./krevon-server update; servers never update themselves), and
        this TV's switch for the notice about it (2026-11-30)."""
        from krevon.qt import server_notice
        rows = []
        a = ServerNotice.shared().available()
        if a:
            rows.append({"title": "Server update",
                         "status": f"Krevon {a['version']} is available — whoever looks "
                                   "after the server installs it",
                         "actionable": False, "key": ""})
        on = server_notice.enabled()
        rows.append({"title": "Server update notices",
                     "status": ("On — shown in the Guide and Settings until dismissed (OK to turn off)"
                                if on else "Off — this TV does not show them (OK to turn on)"),
                     "actionable": True, "key": "update:notices"})
        return rows

    def _windows_update_rows(self, wu, player_update) -> list:
        """The Windows player: updates come from its server through the
        updater set up at install (krevon/windows_update.py)."""
        st = wu.status()
        mine = st.get("installed") or {}
        rows = [{"title": "Installed version",
                 "status": f"Krevon {mine.get('version')} · build {mine.get('number')}",
                 "actionable": False, "key": ""}]
        with self._upd_lock:
            busy, msg = self._upd_busy, self._upd_msg
        offer = st.get("available")
        if isinstance(offer, dict) and not busy:
            rows.append({"title": "Update now",
                         "status": msg or f"Update to {st.get('describe')} — Krevon closes and starts again (OK)",
                         "actionable": True, "key": "update:now"})
        else:
            rows.append({"title": "Updates",
                         "status": msg or (str(st.get("describe") or "").capitalize()
                                           or "Not checked yet"),
                         "actionable": False, "key": ""})
        rows.append({"title": "Check now",
                     "status": "Working…" if busy else "Ask the server for a newer version (OK)",
                     "actionable": not busy, "key": "update:check"})
        auto = player_update.auto_enabled()
        rows.append({"title": "Update automatically at night",
                     "status": ("On — between 3 and 5 AM, while Krevon runs (OK to turn off)"
                                if auto else "Off — only Update now (OK to turn on)"),
                     "actionable": True, "key": "update:auto"})
        return rows + self._server_update_rows()

    def _windows_update_action(self, key: str, wu) -> bool:
        """Update now / Check now on Windows. True when handled."""
        import threading as _threading
        if key not in ("update:now", "update:check"):
            return False
        with self._upd_lock:
            if self._upd_busy:
                return True
            self._upd_busy, self._upd_msg = True, None

        def run():
            msg = None
            try:
                if key == "update:check":
                    master = (self._read_main_config().get("master_url") or "").strip()
                    if master:
                        wu.check(master)
                    else:
                        msg = "No server set (This Player → Server)"
                else:
                    import json
                    import urllib.request
                    port = int(self._read_main_config().get("server_port") or 7979)
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/system/windows-update/now",
                        method="POST", headers={"User-Agent": "Krevon-Player"})
                    with urllib.request.urlopen(req, timeout=600) as r:
                        msg = json.loads(r.read() or b"{}").get("message")
            except Exception as e:  # noqa: BLE001
                msg = f"Update failed: {e}"
            with self._upd_lock:
                self._upd_busy, self._upd_msg, self._upd_dirty = False, msg, True
        _threading.Thread(target=run, daemon=True, name="Krevon-WindowsUpdate").start()
        return True

    def _update_action(self, key: str) -> None:
        import threading as _threading
        from krevon import player_update
        if key == "update:notices":
            from krevon.qt import server_notice
            self._write_main_config_key("server_update_notices", not server_notice.enabled())
            if not server_notice.enabled():
                ServerNotice.shared().hide()
            return
        try:
            from krevon import windows_update
        except ImportError:
            windows_update = None
        if (windows_update is not None and windows_update.applies()
                and self._windows_update_action(key, windows_update)):
            return
        if key == "update:auto":
            self._write_main_config_key("player_auto_update", not player_update.auto_enabled())
            return
        if key == "update:now":
            target = player_update.status().get("available")
            ok, message = player_update.start(str(target)) if target else (False, "Nothing to update to")
            with self._upd_lock:
                self._upd_msg = message
            return
        if key == "update:check":
            with self._upd_lock:
                if self._upd_busy:
                    return
                self._upd_busy, self._upd_msg = True, None

            def run():
                try:
                    master = (self._read_main_config().get("master_url") or "").strip()
                    if master:
                        player_update.check(master)
                        msg = None
                    else:
                        msg = "No server set (This Player → Server)"
                except Exception as e:  # noqa: BLE001
                    msg = f"Check failed: {e}"
                with self._upd_lock:
                    self._upd_busy, self._upd_msg, self._upd_dirty = False, msg, True
            _threading.Thread(target=run, daemon=True, name="Krevon-UpdateCheck").start()

    @staticmethod
    def _stamp_actionable_pos(rows: list) -> list:
        """Tag each row with actionablePos: its ordinal among
        actionable rows (−1 for info rows). The QML delegate
        highlights when actionablePos === settingsBridge.contentIndex
        + focusZone == 'content' (direct bind — the L2 lesson)."""
        p = 0
        for r in rows:
            if r.get("actionable"):
                r["actionablePos"] = p
                p += 1
            else:
                r["actionablePos"] = -1
        return rows

    def _actionable_keys(self) -> list:
        return [r["key"] for r in self._section_rows if r.get("actionable")]

    def _refresh_section_rows(self) -> None:
        """Rebuild the current section's rows now + resync the
        content-zone clamp + notify QML. Used by actions that change
        rows without changing the rebuild key (channel toggle, the
        server picker)."""
        self._section_rows = self._stamp_actionable_pos(
            self._build_section_rows(self._selected_index))
        SettingsState.shared().set_content_row_count(
            len(self._actionable_keys()))
        self.sectionRowsChanged.emit()

    def _activate_row(self) -> None:
        """OK pressed in the content zone — act on the focused
        actionable row of the current section."""
        idx = self._selected_index
        keys = self._actionable_keys()
        pos = self._content_index
        if pos < 0 or pos >= len(keys):
            return
        key = keys[pos]
        if idx == 0 and key == "edit:player_name":
            cfg = self._read_main_config()
            SettingsState.shared().start_keyboard(
                "player_name", "Player name",
                cfg.get("bonjour_name") or "")
            return
        if idx == 0 and key == "server:open":
            self._start_bonjour_scan()
            SettingsState.shared().start_server_picker()
            self._sp_active = True   # so the refresh builds picker rows
            self._refresh_section_rows()
            return
        if idx == 0 and key == "login:toggle":
            from krevon.qt import windows_autostart
            windows_autostart.set_enabled(not windows_autostart.enabled())
            self._refresh_section_rows()
            return
        if idx == 0 and key == "sync:now":
            self._start_sync()
            self._refresh_section_rows()
            return
        if idx == 0 and key == "server:rescan":
            self._start_bonjour_scan()
            self._refresh_section_rows()
            return
        if idx == 0 and key == "server:cancel":
            SettingsState.shared().stop_server_picker()
            self._sp_active = False
            self._refresh_section_rows()
            return
        if idx == 0 and key == "server:manual":
            cfg = self._read_main_config()
            SettingsState.shared().stop_server_picker()
            self._sp_active = False
            SettingsState.shared().start_keyboard(
                "server", "Server address (http:// or https://)",
                cfg.get("master_url") or "")
            return
        if idx == 0 and key.startswith("srv:"):
            url = key[len("srv:"):]
            try:
                self._write_main_config_key("master_url", url)
            except Exception as e:  # noqa: BLE001
                _log.warning("server pick write failed: %s", e)
            SettingsState.shared().stop_server_picker()
            self._sp_active = False
            self._refresh_section_rows()
            return
        if idx == 7 and key.startswith("update:"):
            self._update_action(key)
            self._refresh_section_rows()
            return
        if idx == 1 and key == "__setpin__":
            # Open the keypad to set / change / clear the PIN. Being
            # unlocked (you can only see this row once unlocked, or
            # when no PIN is set) is proof of the old PIN.
            SettingsState.shared().start_set_pin()
            return
        if idx == 3 and key.startswith("bt:"):
            _, op, mac = key.split(":", 2)
            self._bt_action(mac, forget=(op == "forget"))
            self._refresh_section_rows()
            return
        if idx == 4 and key.startswith("core:"):
            self._start_core_install(key[len("core:"):])
            self._refresh_section_rows()
            return
        if idx == 2:  # Playback — subtitle default / audio output
            try:
                from krevon import player_settings_store
                if key == "subs:toggle":
                    new = not player_settings_store.get_subtitles_default_on()
                    player_settings_store.set_subtitles_default_on(new)
                    # Update the live sticky-subs flag so the next
                    # clip transition within the current channel honors
                    # the new default; the per-tune seed in tuner.py
                    # handles subsequent channel changes. (Live mid-
                    # clip subtitle on/off is the remote's subtitle
                    # button, not this default preference.)
                    try:
                        from krevon.qt import mpv_item as _mpv
                        if new:
                            _mpv.set_sticky_subs(True)
                        else:
                            _mpv.clear_sticky_subs()
                    except Exception:
                        pass
                elif key.startswith("sink:"):
                    self._pactl_set_default_sink(key[len("sink:"):])
                self._section_rows = self._stamp_actionable_pos(
                    self._build_section_rows(idx))
                self.sectionRowsChanged.emit()
            except Exception as e:  # noqa: BLE001
                _log.warning("Playback action failed: %s", e)
            return
        if idx == 1:  # Channels — toggle this channel's hidden state
            try:
                from krevon import player_settings_store
                ch = int(key)
                cur = set(player_settings_store.get_disabled_channels())
                if ch in cur:
                    cur.discard(ch)
                else:
                    cur.add(ch)
                player_settings_store.set_disabled_channels(sorted(cur))
                # Rebuild so the row's status flips immediately.
                self._section_rows = self._stamp_actionable_pos(
                    self._build_section_rows(idx))
                self.sectionRowsChanged.emit()
            except Exception as e:  # noqa: BLE001
                _log.warning("Channels toggle failed: %s", e)

    def _tick(self) -> None:
        snap = SettingsState.shared().snapshot()
        # The server-update card shown with Settings goes when Settings
        # goes, however it was closed.
        notice = ServerNotice.shared()
        if not snap["visible"]:
            notice.hide("settings")
        nsnap = notice.snapshot()
        if nsnap != self._notice:
            self._notice = nsnap
            self.noticeChanged.emit()
        # Keep local mirrors in sync FIRST so _activate_row (below)
        # reads the current selected/content indices.
        if snap["visible"] != self._visible:
            self._visible = snap["visible"]
            self.visibleChanged.emit()
        if snap["selected_index"] != self._selected_index:
            self._selected_index = snap["selected_index"]
            self.selectedIndexChanged.emit()
        if snap["focus_zone"] != self._focus_zone:
            self._focus_zone = snap["focus_zone"]
            self.focusZoneChanged.emit()
        if snap["content_index"] != self._content_index:
            self._content_index = snap["content_index"]
            self.contentIndexChanged.emit()

        # Keypad gate mirrors (Part B). Mirror channels_unlocked
        # BEFORE the row-rebuild below so _build_section_rows sees the
        # post-unlock state in the same tick the PIN was accepted.
        if snap["channels_unlocked"] != self._channels_unlocked:
            self._channels_unlocked = snap["channels_unlocked"]
            self.channelsUnlockedChanged.emit()
        if snap["channel_lock_required"] != self._channel_lock_required:
            self._channel_lock_required = snap["channel_lock_required"]
            self.channelLockRequiredChanged.emit()
        if snap["pin_entry_active"] != self._pin_entry_active:
            self._pin_entry_active = snap["pin_entry_active"]
            self.pinEntryActiveChanged.emit()
        if snap["pin_mode"] != self._pin_mode:
            self._pin_mode = snap["pin_mode"]
            self.pinModeChanged.emit()
        if snap["keypad_index"] != self._keypad_index:
            self._keypad_index = snap["keypad_index"]
            self.keypadIndexChanged.emit()
        if snap["pin_buffer_len"] != self._pin_buffer_len:
            self._pin_buffer_len = snap["pin_buffer_len"]
            self.pinBufferLenChanged.emit()
        if snap["pin_error"] != self._pin_error:
            self._pin_error = snap["pin_error"]
            self.pinErrorChanged.emit()

        # Keyboard mirrors (L3b-2).
        if snap["kb_active"] != self._kb_active:
            self._kb_active = snap["kb_active"]
            self.kbActiveChanged.emit()
        if snap["kb_title"] != self._kb_title:
            self._kb_title = snap["kb_title"]
            self.kbTitleChanged.emit()
        if snap["kb_buffer"] != self._kb_buffer:
            self._kb_buffer = snap["kb_buffer"]
            self.kbBufferChanged.emit()
        if snap["kb_row"] != self._kb_row:
            self._kb_row = snap["kb_row"]
            self.kbRowChanged.emit()
        if snap["kb_col"] != self._kb_col:
            self._kb_col = snap["kb_col"]
            self.kbColChanged.emit()
        if snap["kb_shift"] != self._kb_shift:
            self._kb_shift = snap["kb_shift"]
            self.kbShiftChanged.emit()
        if snap["kb_keys"] != self._kb_keys or snap["kb_wide"] != self._kb_wide:
            self._kb_keys = list(snap["kb_keys"])
            self._kb_wide = list(snap["kb_wide"])
            self.kbKeysChanged.emit()
        # Typing from the phone while the keyboard is up (_PhoneTyping).
        _PhoneTyping.shared().keep(snap)
        if snap["kb_error"] != self._kb_error:
            self._kb_error = snap["kb_error"]
            self.kbErrorChanged.emit()

        # Keyboard commit — state validated, the bridge owns the
        # confs/main_config.json write. bonjour_name empty → remove
        # the key (fall back to hostname); master_url change needs a
        # player restart to fully take effect (status row says so).
        if snap["kb_commit_tick"] != self._kb_commit_tick:
            self._kb_commit_tick = snap["kb_commit_tick"]
            fld = snap["kb_commit_field"]
            val = snap["kb_commit_value"]
            try:
                if fld == "player_name":
                    self._write_main_config_key(
                        "bonjour_name", val or None)
                elif fld == "server":
                    self._write_main_config_key("master_url", val)
                # Reflect the new value immediately in the rows.
                self._section_rows = self._stamp_actionable_pos(
                    self._build_section_rows(snap["selected_index"]))
                self.sectionRowsChanged.emit()
            except Exception as e:  # noqa: BLE001
                _log.warning("main_config write (%s) failed: %s",
                             fld, e)

        # Mirror the server-picker flag; a toggle changes This
        # Player's rows so fold it into the rebuild key.
        self._sp_active = snap["server_picker_active"]

        # Bonjour scan results arrived (or scan started) — refresh the
        # picker rows off the GUI thread.
        with self._sp_lock:
            sp_dirty = self._sp_dirty
            if sp_dirty:
                self._sp_dirty = False
        if sp_dirty and self._sp_active:
            self._refresh_section_rows()

        # Core install state changed → refresh the Cores rows.
        with self._cores_lock:
            cores_dirty = self._cores_dirty
            if cores_dirty:
                self._cores_dirty = False
        if cores_dirty and self._selected_index == 4:
            self._refresh_section_rows()

        # "Sync now" progress/result changed → refresh This Player.
        with self._sync_lock:
            sync_dirty = self._sync_dirty
            if sync_dirty:
                self._sync_dirty = False
        if sync_dirty and self._selected_index == 0:
            self._refresh_section_rows()

        # Software Update "Check now" finished → refresh its rows.
        with self._upd_lock:
            upd_dirty = self._upd_dirty
            if upd_dirty:
                self._upd_dirty = False
        if upd_dirty and self._selected_index == 7:
            self._refresh_section_rows()

        # Bluetooth scanner lifecycle: run only while the Bluetooth
        # section (idx 3) is selected and the overlay is up.
        bt_should_run = (self._visible and self._selected_index == 3)
        with self._bt_lock:
            bt_running = self._bt_running
            bt_dirty = self._bt_dirty
            if bt_dirty:
                self._bt_dirty = False
        if bt_should_run and not bt_running:
            self._bt_start()
        elif bt_running and not bt_should_run:
            self._bt_stop_scan()
        if bt_dirty and bt_should_run:
            self._refresh_section_rows()

        # Rebuild section rows when the selected section changes OR
        # the Channels lock state flips (unlock must reveal the list)
        # OR the server picker opens/closes.
        key = (snap["selected_index"], snap["channels_unlocked"],
               snap["channel_lock_required"], snap["server_picker_active"])
        if key != self._section_rows_key:
            self._section_rows_key = key
            self._section_rows = self._stamp_actionable_pos(
                self._build_section_rows(snap["selected_index"]))
            SettingsState.shared().set_content_row_count(
                len(self._actionable_keys()))
            self.sectionRowsChanged.emit()

        # OK in the content zone fires the focused row's action.
        if snap["activate_tick"] != self._activate_tick:
            self._activate_tick = snap["activate_tick"]
            self.activateTickChanged.emit()
            if snap["focus_zone"] == "content":
                self._activate_row()
                # Row count may have changed (rare); keep clamp synced.
                SettingsState.shared().set_content_row_count(
                    len(self._actionable_keys()))

    # ----- Properties (QML binds these) -----------------------------

    @Property("QVariantList", notify=sectionRowsChanged)
    def sectionRows(self):
        return self._section_rows

    @Property(bool, notify=visibleChanged)
    def visible(self) -> bool:
        return self._visible

    @Property(bool, notify=noticeChanged)
    def noticeVisible(self) -> bool:
        return bool(self._notice.get("visible"))

    @Property(str, notify=noticeChanged)
    def noticeTitle(self) -> str:
        return str(self._notice.get("title") or "")

    @Property(str, notify=noticeChanged)
    def noticeText(self) -> str:
        return str(self._notice.get("text") or "")

    @Property(str, notify=noticeChanged)
    def noticeHint(self) -> str:
        return str(self._notice.get("hint") or "")

    @Property(int, notify=selectedIndexChanged)
    def selectedIndex(self) -> int:
        return self._selected_index

    @Property(str, notify=focusZoneChanged)
    def focusZone(self) -> str:
        return self._focus_zone

    @Property(int, notify=contentIndexChanged)
    def contentIndex(self) -> int:
        return self._content_index

    @Property(int, notify=activateTickChanged)
    def activateTick(self) -> int:
        return self._activate_tick

    # ----- Part B: channel-lock keypad gate -------------------------

    @Property(bool, notify=pinEntryActiveChanged)
    def pinEntryActive(self) -> bool:
        return self._pin_entry_active

    @Property(str, notify=pinModeChanged)
    def pinMode(self) -> str:
        return self._pin_mode

    @Property(int, notify=keypadIndexChanged)
    def keypadIndex(self) -> int:
        return self._keypad_index

    @Property(int, notify=pinBufferLenChanged)
    def pinBufferLen(self) -> int:
        return self._pin_buffer_len

    @Property(bool, notify=pinErrorChanged)
    def pinError(self) -> bool:
        return self._pin_error

    @Property(bool, notify=channelsUnlockedChanged)
    def channelsUnlocked(self) -> bool:
        return self._channels_unlocked

    @Property(bool, notify=channelLockRequiredChanged)
    def channelLockRequired(self) -> bool:
        return self._channel_lock_required

    # ----- L3b-2: on-screen QWERTY keyboard -------------------------

    @Property(bool, notify=kbActiveChanged)
    def kbActive(self) -> bool:
        return self._kb_active

    @Property(str, notify=kbTitleChanged)
    def kbTitle(self) -> str:
        return self._kb_title

    @Property(str, notify=kbBufferChanged)
    def kbBuffer(self) -> str:
        return self._kb_buffer

    @Property(int, notify=kbRowChanged)
    def kbRow(self) -> int:
        return self._kb_row

    @Property(int, notify=kbColChanged)
    def kbCol(self) -> int:
        return self._kb_col

    @Property("QVariantList", notify=kbKeysChanged)
    def kbKeys(self):
        """The row's key labels (settings_state._kb_keys)."""
        return self._kb_keys

    @Property("QVariantList", notify=kbKeysChanged)
    def kbWide(self):
        """Which keys are the wide ones (space, ⌫, 123, Done …)."""
        return self._kb_wide

    @Property(bool, notify=kbShiftChanged)
    def kbShift(self) -> bool:
        return self._kb_shift

    @Property(str, notify=kbErrorChanged)
    def kbError(self) -> str:
        return self._kb_error

    # ----- Invokable actions (QML key handlers call these) ----------

    @Slot()
    def dismiss(self) -> None:
        SettingsState.shared().dismiss()

    @Slot(str)
    def kbType(self, text: str) -> None:
        SettingsState.shared().kb_type(text)
        SettingsState.shared().notify_changed()

    @Slot()
    def kbBackspace(self) -> None:
        SettingsState.shared().kb_backspace()
        SettingsState.shared().notify_changed()

    @Slot()
    def kbEnter(self) -> None:
        SettingsState.shared().kb_press()
        SettingsState.shared().notify_changed()

    @Slot(int)
    def moveFocus(self, delta: int) -> None:
        SettingsState.shared().move_focus(delta)

    @Slot()
    def enterContent(self) -> None:
        SettingsState.shared().enter_content()

    @Slot()
    def exitContent(self) -> None:
        SettingsState.shared().exit_content()

    @Slot()
    def activate(self) -> None:
        SettingsState.shared().activate()


class _PhoneTyping:
    """Settings' keyboard typed from the phone (2026-12-07): while it is
    up, a thread reports it to this player's own API (POST
    /player/typing, krevon/typing_relay.py: the phone remotes then show a
    typing box) and takes the phone's words from GET /player/typing/inbox
    into the keyboard; the phone's Done is the keyboard's Done. The API
    runs in another process, hence HTTP on 127.0.0.1."""

    _inst = None

    @classmethod
    def shared(cls) -> "_PhoneTyping":
        if cls._inst is None:
            cls._inst = cls()
        return cls._inst

    def __init__(self) -> None:
        self._thread = None
        self._snap = None
        self._lock = threading.Lock()

    def keep(self, snap: dict) -> None:
        """The bridge's tick: the keyboard as it is now."""
        with self._lock:
            self._snap = {k: snap.get(k) for k in ("kb_active", "kb_title", "kb_buffer")}
            running = self._thread is not None and self._thread.is_alive()
        if snap.get("kb_active") and not running:
            self._thread = threading.Thread(target=self._run, name="settings-phone-typing", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        import time
        import requests
        from krevon import listen_port
        try:
            from krevon.station_manager import StationManager
            base = f"http://127.0.0.1:{listen_port.port(StationManager().server_conf)}"
        except Exception:  # noqa: BLE001
            base = f"http://127.0.0.1:{listen_port.port()}"
        seq = None
        try:
            while True:
                with self._lock:
                    snap = dict(self._snap or {})
                if not snap.get("kb_active"):
                    break
                title = snap.get("kb_title") or ""
                text = snap.get("kb_buffer") or ""
                try:
                    requests.post(f"{base}/player/typing", timeout=2, json={
                        "kind": "name", "prompt": title, "text": text, "length": len(text),
                        "secure": "pin" in title.lower()})
                    box = requests.get(f"{base}/player/typing/inbox",
                                       params={} if seq is None else {"after": seq}, timeout=2).json()
                    if seq is None:
                        seq = int(box.get("seq") or 0)   # earlier words aren't this keyboard's
                    elif int(box.get("seq") or 0) > seq:
                        seq = int(box["seq"])
                        state = SettingsState.shared()
                        if isinstance(box.get("text"), str):
                            state.kb_set_text(box["text"])
                        if box.get("done"):
                            state.kb_done()
                        state.notify_changed()
                except Exception as e:  # noqa: BLE001
                    _log.debug("settings phone typing: %s", e)
                time.sleep(0.4)
        finally:
            try:
                requests.post(f"{base}/player/typing", timeout=2, json={})
            except Exception:  # noqa: BLE001
                pass
