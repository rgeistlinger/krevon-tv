# Source code for this build of the Krevon server

A built Krevon server image is more than Krevon's own code. It contains a
Debian system, FFmpeg, mpv and other programs and libraries, and a set of
Python packages. Some of them are under the GNU General Public License or
the GNU Lesser General Public License. Those licences give you the right to
the source code of what you received.

## Where the source is

**With the release.** Every release of the Krevon server comes with a
source bundle, published in the same place as the image: the place you
downloaded this release from. The file is named
`krevon-server-<version>-source.tar`, and the release's `manifest.json`
gives its name and checksum. The bundle belongs to that exact build. It
holds:

- Krevon's own source at the commit the image was built from;
- the source package of every Debian package in the image, at the version
  that is installed;
- the source distribution of every Python package in the image, at the
  version that is installed;
- the licence texts, and a list of every component with its version,
  licence and file.

Some Python packages ship ready-built libraries inside them. The bundle's
`README.txt` names each of those and says plainly where the source of an
embedded library is in the bundle and where it could not be established
automatically.

**On request.** If you cannot obtain the source of any component of a
release at the version shipped, ask for it, naming the release: open an
issue at <https://github.com/rgeistlinger/krevon-tv/issues>, or use the
contact details on <https://krevon.tv>. It will be provided, for at least
three years after the release that contained it.

**Which build is this?** `GET /version` on a running server shows the
version and the build (the commit). In a release folder, `manifest.json`
has both.

## The server apps and the Windows player

The Mac and Windows server apps and the Windows player carry programs and
libraries of their own, besides Krevon's code. Each release publishes their
source beside the installers:

- `Krevon-Server-<version>-mac-source.tar`: what the Mac server app carries
  (FFmpeg, mpv, Pango, Tesseract, their libraries, CPython), every tarball
  its build scripts fetched, with the scripts.
- `Krevon-Server-<version>-windows-source.tar`: what the Windows server app
  carries: FFmpeg and mpv with every library they are built with, at the
  commits they were built from, and the two build scripts
  (`windows/server/ffmpeg-build.sh`, `mpv-build.sh`); MSYS2's source
  packages for Pango and Tesseract; CPython.

The Windows player's `libmpv-2.dll` and FFmpeg DLLs are the same builds as
the Windows server app's, so their source is that same file.

The Windows player is also built on Qt 6.11.0 through PySide6 6.11.0, used
unmodified, under the GNU Lesser General Public License version 3. Their
source is published by The Qt Company: Qt at
<https://download.qt.io/official_releases/qt/6.11/6.11.0/> and Qt for Python
at <https://download.qt.io/official_releases/QtForPython/pyside6/>. The
player loads Qt from the DLLs in its own folder, so a different build of Qt
can be put in their place. The offer on request above covers Qt and
PySide6 as well.

## Licences

- Krevon's own code: Mozilla Public License 2.0, see `LICENSE` and `NOTICE`.
- Everything else, with versions and licences: `THIRD_PARTY_NOTICES.md`.
- In the image, each Debian package's licence is in
  `/usr/share/doc/<package>/copyright`, and each Python package's licence
  files are beside it in its `.dist-info` folder.

If you built the image yourself from source (`./krevon-server install
--build`), you are the one who assembled it: the same sources were fetched
by your build from Docker Hub, Debian and the Python package index.
