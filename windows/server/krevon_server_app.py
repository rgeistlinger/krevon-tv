"""Krevon Server for Windows: a tray app that runs the Krevon server (the
same Python code as the Docker image) from the install folder and keeps
it running (2026-11-30: the Mac and Windows servers are part of the
public release).

- The server runs as the signed-in user, in %LOCALAPPDATA%\\Krevon Server
  (confs\\, runtime\\ — its database and settings); its log is
  %LOCALAPPDATA%\\Krevon Server\\Logs\\server.log, rotated at 20 MB.
- It asks to be started again by exiting with 75, after its first setup
  (krevon/install_kind.py RESTART_EXIT_CODE): started again at once. Any
  other exit the app didn't ask for is a crash: started again after 2 s,
  then 4, 8... up to a minute; five minutes up resets the wait.
- Quitting stops the server first: CTRL_BREAK to its process group, then
  terminate after 15 s.
- The tray menu: status, Open Krevon (or Set Up Krevon), Media Folder,
  Start at Login (HKCU Run), Keep This PC Awake, Show Log, Restart, Quit.

Run with the install's own pythonw.exe; the server is started with the
install's python.exe, without a console window.
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from PySide6.QtCore import QObject, QSettings, QTimer, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox, QSystemTrayIcon

APP_NAME = "Krevon Server"
RESTART_EXIT_CODE = 75
PORT_TAKEN_EXIT_CODE = 76      # another program has the server's port
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

# The install: <app>\python\python.exe, <app>\krevon\headless_server.py,
# <app>\tools\ (ffmpeg, ffprobe, mpv), <app>\libs\ (Pango for the printed
# Guide, Tesseract for picture subtitles). KREVON_SERVER_PYTHON and
# KREVON_SERVER_CODE point elsewhere for trying it from a checkout.
APP_DIR = Path(__file__).resolve().parent
PYTHON = Path(os.environ.get("KREVON_SERVER_PYTHON") or APP_DIR / "python" / "python.exe")
CODE = Path(os.environ.get("KREVON_SERVER_CODE") or APP_DIR / "krevon")
TOOLS = Path(os.environ.get("KREVON_SERVER_TOOLS") or APP_DIR / "tools")
# MSYS2's DLLs: Pango and what it loads, for WeasyPrint (the printed Guide
# PDF), and tesseract.exe and what it loads, with its English model in
# libs\tessdata, for reading picture subtitles (pgsrip). One folder, so the
# DLLs both use are there once.
LIBS = Path(os.environ.get("KREVON_SERVER_LIBS") or APP_DIR / "libs")
DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / APP_NAME
LOGS = DATA / "Logs"
LOG = LOGS / "server.log"
STOP_FILE = DATA / "stop-server"


# Fontconfig (Pango's font finder) reads its settings from a file: the
# Windows fonts, a cache in the server's own folder, and the generic
# families the printed Guide names (serif, sans-serif, monospace) as
# fonts every Windows has. Written at each start, so it follows the
# Windows folder and this user's data folder.
def fonts_conf() -> Path:
    from xml.sax.saxutils import escape
    windows = os.environ.get("SYSTEMROOT", r"C:\Windows")
    user_fonts = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Microsoft" / "Windows" / "Fonts"
    generic = {"serif": ("Georgia", "Times New Roman"),
               "sans-serif": ("Arial", "Segoe UI"),
               "monospace": ("Consolas", "Courier New")}
    aliases = "".join(
        f"  <alias><family>{name}</family><prefer>"
        + "".join(f"<family>{f}</family>" for f in fonts)
        + "</prefer></alias>\n" for name, fonts in generic.items())
    text = ('<?xml version="1.0"?>\n<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">\n'
            "<fontconfig>\n"
            f"  <dir>{escape(windows)}\\Fonts</dir>\n"
            f"  <dir>{escape(str(user_fonts))}</dir>\n"
            f"  <cachedir>{escape(str(DATA / 'fontconfig'))}</cachedir>\n"
            f"{aliases}</fontconfig>\n")
    path = DATA / "fonts.conf"
    try:
        if not path.exists() or path.read_text("utf-8") != text:
            path.write_text(text, encoding="utf-8")
    except OSError:
        pass
    return path


def configured_port() -> int:
    try:
        port = int(json.loads((DATA / "confs" / "main_config.json").read_text("utf-8"))["server_port"])
        return port if 1024 <= port <= 65535 else 7979
    except (OSError, ValueError, KeyError, TypeError):
        return 7979


# --- Windows bits -------------------------------------------------------

def keep_awake(on: bool) -> None:
    """Stop Windows sleeping while the server runs (the display may)."""
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except (AttributeError, OSError):
        pass


def start_at_login(on: bool) -> None:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if on:
            pythonw = Path(sys.executable).with_name("pythonw.exe")
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ,
                              f'"{pythonw}" "{Path(__file__).resolve()}"')
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


# --- the server ---------------------------------------------------------

class Supervisor(QObject):
    changed = Signal()
    # (the process that ended, its exit code): queued from the wait
    # thread, so it can arrive after a restart has started the next one.
    _exited = Signal(object, int)

    def __init__(self, settings: QSettings):
        super().__init__()
        self.settings = settings
        self.proc: subprocess.Popen | None = None
        self.state = "stopped"          # stopped / starting / running / waiting
        self.detail = ""
        self.port = 7979
        self.needs_setup = False
        self.want = False
        self.stopping = False
        self.started_at = 0.0
        self.crash_wait = 0
        self.opened_setup = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._launch)
        self._exited.connect(self._on_exit)

    # control

    def start(self) -> None:
        self.want = True
        if self.proc is None:
            self._launch()

    def stop(self) -> None:
        self.want = False
        self._timer.stop()
        self._terminate()
        self._set("stopped")

    def restart(self) -> None:
        self._timer.stop()
        self.crash_wait = 0
        self._terminate()
        self.want = True
        self._launch()

    # launching

    def _env(self) -> dict:
        env = {k: v for k, v in os.environ.items()
               if k.upper() in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE",
                                "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "USERNAME",
                                "COMPUTERNAME", "HOMEDRIVE", "HOMEPATH", "NUMBER_OF_PROCESSORS",
                                "PROCESSOR_ARCHITECTURE", "COMSPEC", "PATHEXT")}
        env.update({
            # libs\ last: tesseract.exe is found there, and a program
            # that looks for a DLL by name finds its own folder's and
            # Windows' first.
            "PATH": os.pathsep.join([str(TOOLS), str(PYTHON.parent),
                                     os.environ.get("SYSTEMROOT", r"C:\Windows") + r"\System32",
                                     str(LIBS)]),
            "PYTHONUTF8": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "KREVON_INSTALL": "windows-app",
            "KREVON_TOOLS_DIR": str(TOOLS),
            "KREVON_VIDEO_ENCODER": "auto",
            "KREVON_STOP_FILE": str(STOP_FILE),
            # The server stops itself when this app is gone (ended in
            # Task Manager, a crash) instead of running on unseen
            # (krevon/supervisor_watch.py).
            "KREVON_SUPERVISOR_PID": str(os.getpid()),
            # WeasyPrint looks for Pango in these folders; fontconfig
            # takes its settings from this file.
            "WEASYPRINT_DLL_DIRECTORIES": str(LIBS),
            "FONTCONFIG_FILE": str(fonts_conf()),
            # Tesseract's language models.
            "TESSDATA_PREFIX": str(LIBS / "tessdata"),
        })
        media = self.settings.value("mediaFolder", "", str)
        if media:
            env["KREVON_MEDIA_ROOT"] = media
        return env

    def _launch(self) -> None:
        DATA.mkdir(parents=True, exist_ok=True)
        LOGS.mkdir(parents=True, exist_ok=True)
        self._rotate_log()
        self.port = configured_port()
        self._set("starting")
        log = open(LOG, "ab", buffering=0)
        try:
            self.proc = subprocess.Popen(
                [str(PYTHON), str(CODE / "headless_server.py")],
                cwd=str(DATA), env=self._env(), stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
        except OSError as e:
            self._note(f"could not start the server: {e}")
            log.close()
            self.proc = None
            self._after_crash("could not start")
            return
        finally:
            pass
        self.started_at = time.time()
        proc = self.proc

        def wait():
            code = proc.wait()
            log.close()
            self._exited.emit(proc, code)

        threading.Thread(target=wait, daemon=True).start()
        threading.Thread(target=self._watch_until_up, args=(proc,), daemon=True).start()

    def _watch_until_up(self, proc) -> None:
        url = f"http://127.0.0.1:{self.port}/system/setup/status"
        for _ in range(180):
            time.sleep(1)
            if self.proc is not proc or proc.poll() is not None:
                return
            try:
                with urllib.request.urlopen(url, timeout=2) as r:
                    status = json.loads(r.read() or b"{}")
            except Exception:  # noqa: BLE001 — not up yet
                continue
            self.needs_setup = bool(status.get("setup_required"))
            self.state = "running"
            self.changed.emit()
            if self.needs_setup and not self.opened_setup:
                self.opened_setup = True
                webbrowser.open(self.portal_url)
            return

    @property
    def portal_url(self) -> str:
        return f"http://localhost:{self.port}/"

    # exits

    def _on_exit(self, proc, code: int) -> None:
        # A restart (the menu, a new media folder) stops the old server
        # and starts the new one before the old one's exit arrives here.
        # That exit is not news: the old server was stopped on purpose,
        # and forgetting self.proc would lose track of the new one (a
        # second start then finds the port taken, and Quit cannot stop it).
        if proc is not self.proc:
            return
        self.proc = None
        if self.stopping:
            return
        if not self.want:
            self._set("stopped")
            return
        if code == RESTART_EXIT_CODE:
            self._note("the server asked to be started again")
            self.crash_wait = 0
            self._launch()
            return
        if code == PORT_TAKEN_EXIT_CODE:
            self._note(f"port {self.port} is taken by another program")
            self._set("waiting", f"Port {self.port} is taken by another program "
                                 "(a Krevon player?); trying again in a minute")
            self._timer.start(60_000)
            return
        if time.time() - self.started_at > 300:
            self.crash_wait = 0
        self._note(f"the server stopped (exit {code})")
        self._after_crash(f"stopped unexpectedly (exit {code})")

    def _after_crash(self, reason: str) -> None:
        self.crash_wait = 2 if not self.crash_wait else min(60, self.crash_wait * 2)
        self._set("waiting", f"The server {reason}; starting it again in {self.crash_wait} s")
        self._timer.start(self.crash_wait * 1000)

    # stopping

    def _terminate(self) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            self.proc = None
            return
        self.stopping = True
        # The server's helpers (a transcription batch, a transcode): the
        # server ends them on a clean stop, but not when it crashed or
        # had to be killed, and a leftover holds files the installer
        # replaces (2026-12-02).
        try:
            import psutil
            helpers = psutil.Process(proc.pid).children(recursive=True)
        except Exception:  # noqa: BLE001
            helpers = []
        try:
            # A clean stop: the server watches for this file
            # (KREVON_STOP_FILE, headless_server.py) — the tray has no
            # console to send it a Ctrl-Break.
            STOP_FILE.write_text("stop", encoding="utf-8")
            proc.wait(15)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            proc.kill()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                pass
        for h in helpers:
            try:
                if h.is_running():
                    h.kill()
            except Exception:  # noqa: BLE001
                pass
        self.proc = None
        self.stopping = False

    # status and log

    def _set(self, state: str, detail: str = "") -> None:
        self.state, self.detail = state, detail
        self.changed.emit()

    def _note(self, line: str) -> None:
        try:
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} Krevon Server: {line}\n")
        except OSError:
            pass

    @staticmethod
    def _rotate_log() -> None:
        try:
            if LOG.stat().st_size > 20_000_000:
                old = LOG.with_suffix(".log.1")
                old.unlink(missing_ok=True)
                LOG.rename(old)
        except OSError:
            pass


# --- the tray -----------------------------------------------------------

class Tray(QObject):

    def __init__(self, app: QApplication):
        super().__init__()
        self.settings = QSettings("Krevon", APP_NAME)
        self.server = Supervisor(self.settings)
        icon = QIcon(str(APP_DIR / "krevon.ico"))
        app.setWindowIcon(icon)
        self.tray = QSystemTrayIcon(icon)
        self.menu = QMenu()
        self.status = QAction("Krevon Server is starting…")
        self.status.setEnabled(False)
        self.open_action = QAction("Open Krevon")
        self.open_action.triggered.connect(lambda: webbrowser.open(self.server.portal_url))
        self.media_action = QAction()
        self.media_action.triggered.connect(lambda: self.choose_media_folder(first=False))
        self.login_action = QAction("Start at Login", checkable=True)
        self.login_action.setChecked(self.settings.value("startAtLogin", True, bool))
        self.login_action.toggled.connect(self.set_start_at_login)
        self.awake_action = QAction("Keep This PC Awake", checkable=True)
        self.awake_action.setChecked(self.settings.value("keepAwake", True, bool))
        self.awake_action.toggled.connect(self.set_keep_awake)
        show_log = QAction("Show Log")
        show_log.triggered.connect(lambda: subprocess.Popen(["explorer", "/select,", str(LOG)]))
        restart = QAction("Restart Server")
        restart.triggered.connect(self.server.restart)
        quit_action = QAction("Quit Krevon Server")
        quit_action.triggered.connect(self.quit)
        for a in (self.status, None, self.open_action, None, self.media_action,
                  self.login_action, self.awake_action, None, show_log, restart, None, quit_action):
            self.menu.addSeparator() if a is None else self.menu.addAction(a)
        self._actions = [show_log, restart, quit_action]
        self.tray.setContextMenu(self.menu)
        self.tray.setToolTip(APP_NAME)
        self.tray.activated.connect(self._clicked)
        self.server.changed.connect(self.refresh)
        self.tray.show()

        start_at_login(self.login_action.isChecked())
        keep_awake(self.awake_action.isChecked())
        if not self.settings.value("askedForMediaFolder", False, bool) and \
                not self.settings.value("mediaFolder", "", str):
            self.settings.setValue("askedForMediaFolder", True)
            self.choose_media_folder(first=True)
        self.refresh()
        self.server.start()

    def _clicked(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick and self.server.state == "running":
            webbrowser.open(self.server.portal_url)

    def refresh(self) -> None:
        s = self.server
        text = {
            "stopped": "Krevon Server is stopped",
            "starting": "Krevon Server is starting…",
            "running": "Krevon Server needs setting up" if s.needs_setup else
                       f"Krevon Server is running (port {s.port})",
            "waiting": s.detail,
        }[s.state]
        self.status.setText(text)
        self.tray.setToolTip(text)
        self.open_action.setText("Set Up Krevon…" if s.needs_setup else "Open Krevon")
        self.open_action.setEnabled(s.state == "running")
        media = self.settings.value("mediaFolder", "", str)
        self.media_action.setText(f"Media Folder: {Path(media).name if media else 'not chosen'}…")

    def choose_media_folder(self, first: bool) -> None:
        if first:
            QMessageBox.information(
                None, APP_NAME,
                "Choose the folder your TV shows, movies, commercials and bumps "
                "are in. Setup lets you say which of its folders is which.")
        current = self.settings.value("mediaFolder", "", str)
        path = QFileDialog.getExistingDirectory(None, "Krevon media folder", current or str(Path.home()))
        if not path:
            return
        path = os.path.normpath(path)
        changed = path != current
        self.settings.setValue("mediaFolder", path)
        self.refresh()
        if changed and not first:
            self.server.restart()

    def set_start_at_login(self, on: bool) -> None:
        self.settings.setValue("startAtLogin", on)
        start_at_login(on)

    def set_keep_awake(self, on: bool) -> None:
        self.settings.setValue("keepAwake", on)
        keep_awake(on)

    def quit(self) -> None:
        self.status.setText("Krevon Server is stopping…")
        self.server.stop()
        keep_awake(False)
        self.tray.hide()
        QApplication.quit()


def main() -> int:
    # One tray app per user: a second start just quits.
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\KrevonServerTray")
    if ctypes.windll.kernel32.GetLastError() == 183:   # ERROR_ALREADY_EXISTS
        return 0
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    tray = Tray(app)
    rc = app.exec()
    del tray, mutex
    return rc


if __name__ == "__main__":
    sys.exit(main())
