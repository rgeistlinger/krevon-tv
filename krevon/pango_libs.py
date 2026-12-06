"""The Mac server app's own Pango, for the printed Guide (2026-12-01).

The printed Guide is a PDF made by WeasyPrint, which opens libpango,
libpangoft2, libgobject, libharfbuzz, libharfbuzz-subset and
libfontconfig with dlopen() by name. The Docker image has Debian's;
Krevon Server.app carries its own in Contents/Resources/tools/pango/lib
(built by krevon-apple's Server/build-pango.sh). A library name alone
finds nothing there: the app runs under the hardened runtime, which
ignores DYLD_LIBRARY_PATH. So prepare(), called before WeasyPrint is
imported, sends WeasyPrint's dlopen() calls for those libraries to the
bundled files by full path, and points fontconfig at a configuration
written into the server's data folder that lists macOS's own fonts and
keeps its cache beside it.

Everywhere else (Docker, Linux, Windows, a Mac without the bundled
folder) prepare() does nothing. The Windows server app finds its Pango
through WEASYPRINT_DLL_DIRECTORIES instead.
"""
from __future__ import annotations

import os
import sys
import threading
from typing import Optional
from xml.sax.saxutils import escape

PANGO_FILE = "libpango-1.0.0.dylib"

# (part of the name WeasyPrint asks for, bundled file or None). In this
# order: "pangoft2-1.0" before "pango-1.0", the harfbuzz parts before
# plain harfbuzz. None: not bundled, and never looked for elsewhere (a
# copy from another install would mix with the bundled harfbuzz).
_FAMILIES = (
    ("gobject-2.0", "libgobject-2.0.0.dylib"),
    ("pangoft2-1.0", "libpangoft2-1.0.0.dylib"),
    ("pango-1.0", PANGO_FILE),
    ("harfbuzz-subset", "libharfbuzz-subset.0.dylib"),
    ("harfbuzz-vector", None),
    ("harfbuzz", "libharfbuzz.0.dylib"),
    ("fontconfig", "libfontconfig.1.dylib"),
)

FONT_DIRS = ("/System/Library/Fonts", "/Library/Fonts", "~/Library/Fonts")

# The generic families the printed Guide names, as fonts every Mac since
# macOS 15 has (2026-12-02): without them fontconfig matched "sans-serif"
# to whatever sorted first, and on macOS 15 that was a hidden Tamil
# system font (.Zither-Tamil), so the Guide's cover date printed as
# garbage. The Windows app names its own the same way.
GENERIC_FAMILIES = (
    ("serif", ("Charter", "Georgia", "Times New Roman")),
    ("sans-serif", ("Helvetica Neue", "Helvetica", "Arial")),
    ("monospace", ("Menlo", "Courier New")),
)

_lock = threading.Lock()
_ready: Optional[str] = None


def lib_dir() -> Optional[str]:
    """The bundled Pango folder, or None where there is none."""
    if sys.platform != "darwin":
        return None
    tools = os.environ.get("KREVON_TOOLS_DIR")
    if not tools:
        return None
    # The app sets KREVON_TOOLS_DIR to tools/bin (ffmpeg and the rest);
    # pango sits beside bin, in tools/pango (2026-12-01: looked for in
    # tools/bin/pango, so the app's own Pango was never found).
    for base in (tools, os.path.dirname(os.path.normpath(tools))):
        folder = os.path.join(base, "pango", "lib")
        if os.path.isfile(os.path.join(folder, PANGO_FILE)):
            return folder
    return None


def bundled(name: str, folder: str) -> Optional[str]:
    """The bundled file for a library name WeasyPrint asks for: a full
    path, "" for one of these libraries that isn't bundled, None for
    any other library."""
    if not isinstance(name, str) or os.sep in name:
        return None
    low = name.lower()
    for part, file in _FAMILIES:
        if part in low:
            return os.path.join(folder, file) if file else ""
    return None


def fonts_conf(cache_dir: str) -> str:
    dirs = "\n".join(f"  <dir>{escape(d)}</dir>" for d in FONT_DIRS)
    aliases = "".join(
        f"  <alias><family>{name}</family><prefer>"
        + "".join(f"<family>{escape(f)}</family>" for f in fonts)
        + "</prefer></alias>\n" for name, fonts in GENERIC_FAMILIES)
    return (
        '<?xml version="1.0"?>\n'
        '<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">\n'
        "<!-- Written by Krevon Server for its printed Guide: macOS's own fonts. -->\n"
        "<fontconfig>\n"
        f"{dirs}\n"
        f"  <cachedir>{escape(cache_dir)}</cachedir>\n"
        f"{aliases}"
        "</fontconfig>\n")


def _write_fonts_conf(data_dir: str) -> str:
    """runtime/fontconfig/fonts.conf in the data folder (rewritten only
    when it changes); returns its path."""
    folder = os.path.join(os.path.abspath(data_dir), "runtime", "fontconfig")
    cache = os.path.join(folder, "cache")
    os.makedirs(cache, exist_ok=True)
    path = os.path.join(folder, "fonts.conf")
    text = fonts_conf(cache)
    try:
        with open(path, encoding="utf-8") as fh:
            same = fh.read() == text
    except OSError:
        same = False
    if not same:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    return path


def _send_dlopen_to(folder: str) -> None:
    import cffi

    original = cffi.FFI.dlopen
    if getattr(original, "_krevon_pango", None):
        return

    def dlopen(self, name, flags=0):
        path = bundled(name, folder)
        if path == "":
            raise OSError(f"{name} is not part of Krevon Server's Pango")
        return original(self, path or name, flags)

    dlopen._krevon_pango = folder
    cffi.FFI.dlopen = dlopen


def prepare(data_dir: Optional[str] = None) -> Optional[str]:
    """Make the bundled Pango what WeasyPrint opens. Call before
    importing weasyprint. Returns the bundled folder, or None where
    there is none (then nothing is changed)."""
    global _ready
    folder = lib_dir()
    if folder is None:
        return None
    with _lock:
        if _ready != folder:
            if not os.environ.get("FONTCONFIG_FILE"):
                os.environ["FONTCONFIG_FILE"] = _write_fonts_conf(
                    data_dir or os.getcwd())
            _send_dlopen_to(folder)
            _ready = folder
    return folder
