# krevon-player.spec — PyInstaller spec for the Windows Krevon player.
#
# Build (from the repo root, inside the x64 venv on Windows):
#     pip install pyinstaller
#     pyinstaller packaging\krevon-player.spec
# Output: dist\KrevonPlayer\KrevonPlayer.exe (onedir).
#
# STATUS: FIRST DRAFT, UNTESTED. The hard part is QtWebEngine bundling —
# PySide6's built-in PyInstaller hook should pull QtWebEngineProcess.exe +
# its ICU/locale/resource data automatically when QtWebEngineQuick is
# imported; if the packaged app can't start Chromium, that hook (and the
# Qt resources path) is the first thing to check. Expect to iterate on
# hiddenimports too (the spawned API server imports krevon.server.api.*
# dynamically). See memory/backlog/windows_player.md for context.
#
# Frozen-path note: krevon_player_qt.py:_resolve_qml_path() already routes
# through platform_compat.resource_path() (sys._MEIPASS-aware); the server
# static dir resolves via dirname(__file__) which PyInstaller preserves.

import os
import sys

from PyInstaller.utils.hooks import collect_submodules

REPO = os.path.abspath(os.getcwd())

# The spawned FastAPI server imports krevon.server.api.* dynamically, so
# collect every krevon submodule rather than relying on static analysis.
hidden = collect_submodules("krevon")
# sqlean.py: the SQLite that writes a sync's changed pages in place
# (krevon/db_pages.py). Imported only inside the page process.
hidden += collect_submodules("sqlean")

# Bundled read-only data: the QML scene + the web-channel UI static assets.
# (confs/ is NOT bundled — main_config.json is written at runtime by the
# first-run setup wizard, and station configs sync from the master.)
datas = [
    (os.path.join(REPO, "krevon", "qt", "qml"), os.path.join("krevon", "qt", "qml")),
    (os.path.join(REPO, "krevon", "server", "static"), os.path.join("krevon", "server", "static")),
    # Data files that live next to the code (2026-11-29: the station
    # schema was missing from the build, so station settings went
    # unchecked on Windows): the schema and the fonts some screens use.
    (os.path.join(REPO, "krevon", "station_config_schema.json"), "krevon"),
    (os.path.join(REPO, "krevon", "assets"), os.path.join("krevon", "assets")),
    # Updates (krevon/windows_update.py): the release key's public half,
    # to check an update's signature, and this build's number.
    (os.path.join(REPO, "install", "release-signing-key.pem"), "install"),
    # The remote bridge (pure stdlib + requests) is loaded by-path and run
    # in-process by the player so the app responds to the physical remote.
    (os.path.join(REPO, "windows", "remote_bridge"), os.path.join("windows", "remote_bridge")),
]

# Licences (2026-12-03): Krevon's own, the notices for what it carries, and
# where its source is. mpv's and FFmpeg's licence texts are added below,
# from beside libmpv-2.dll.
for _name in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md", "SOURCE.md"):
    datas.append((os.path.join(REPO, _name), "licenses"))

_build_json = os.path.join(REPO, "krevon", "windows_build.json")
if not os.path.exists(_build_json):
    # Without it the installed player has no build number: the updater
    # refuses to install anything over it (apply-update.ps1), so the player
    # could never update. Stop the build instead of shipping that.
    raise SystemExit("SPEC: krevon/windows_build.json is missing; it carries "
                     "the build number updates compare against. Write it "
                     "before building.")
datas.append((_build_json, "krevon"))
print("SPEC: build info", open(_build_json).read().strip())

# libmpv: the player dlopen's libmpv-2.dll at runtime (python-mpv finds it
# on %PATH%). Bundle it next to the exe. The venv Scripts dir is where it
# lives in the dev VM; adjust if yours is elsewhere.
binaries = []
_libmpv_cands = (
    os.path.join(os.path.dirname(sys.executable), "libmpv-2.dll"),  # venv Scripts
    os.path.join(sys.prefix, "Scripts", "libmpv-2.dll"),
    os.path.join(REPO, "libmpv-2.dll"),
)
for cand in _libmpv_cands:
    if os.path.exists(cand):
        binaries.append((os.path.abspath(cand), "."))
        print("SPEC: bundling libmpv-2.dll from", cand)
        # Krevon's libmpv (windows/server/mpv-build.sh, 2026-12-03) uses
        # FFmpeg's DLLs rather than carrying FFmpeg inside it: bundle the
        # ones beside it (the FFmpeg from windows/server/ffmpeg-build.sh).
        import glob as _glob
        import re as _re
        for _dll in sorted(_glob.glob(os.path.join(os.path.dirname(cand), "*.dll"))):
            if _re.match(r"(avcodec|avdevice|avfilter|avformat|avutil|swresample|swscale)-\d+\.dll$",
                         os.path.basename(_dll), _re.I):
                binaries.append((os.path.abspath(_dll), "."))
                print("SPEC: bundling", os.path.basename(_dll))
        for _lic in ("mpv-LICENSE.txt", "FFmpeg-LICENSE.txt"):
            _p = os.path.join(os.path.dirname(cand), _lic)
            if os.path.exists(_p):
                datas.append((os.path.abspath(_p), "licenses"))
            else:
                print("SPEC: *** WARNING", _lic, "NOT FOUND beside libmpv-2.dll ***")
        break
else:
    print("SPEC: *** WARNING libmpv-2.dll NOT FOUND ***", _libmpv_cands)

# SDL2.dll — libretro controller input + emulator audio. Same dirs as
# libmpv (installed next to it in the venv Scripts). Without this the frozen
# build logs "SDL2 unavailable" and games have no controller/audio.
_sdl_cands = (
    os.path.join(os.path.dirname(sys.executable), "SDL2.dll"),
    os.path.join(sys.prefix, "Scripts", "SDL2.dll"),
    os.path.join(REPO, "SDL2.dll"),
)
for cand in _sdl_cands:
    if os.path.exists(cand):
        binaries.append((os.path.abspath(cand), "."))
        print("SPEC: bundling SDL2.dll from", cand)
        break
else:
    print("SPEC: *** WARNING SDL2.dll NOT FOUND (games input/audio off) ***", _sdl_cands)

# App icon — the same artwork as the macOS player (generated from
# krevon-apple's AppIcon 1024px master into a multi-size .ico). Embedded
# into KrevonPlayer.exe so the taskbar / Alt-Tab / shortcut all show it.
_icon = os.path.join(REPO, "packaging", "icons", "krevon.ico")
if os.path.exists(_icon):
    print("SPEC: app icon", _icon)
else:
    print("SPEC: *** WARNING app icon NOT FOUND (exe gets default) ***", _icon)
    _icon = None

a = Analysis(
    [os.path.join(REPO, "krevon_player_qt.py")],
    pathex=[REPO],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden,
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="KrevonPlayer",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    # Windowed: a double-click opens the app cleanly with NO console window.
    # Logs still go to runtime/krevon.log (under %LOCALAPPDATA%\Krevon), so
    # debugging is unaffected. (Was console=True during bring-up.)
    console=False,
    target_arch=None,        # build x64; WoA runs it under x64 emulation
    codesign_identity=None,  # Authenticode signing is a later step
    entitlements_file=None,
    icon=_icon,              # same artwork as the macOS player
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="KrevonPlayer",
)
