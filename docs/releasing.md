# Releasing the server

This page is for the person who publishes Krevon. It describes how to cut a
release of the server, what a release consists of, what to upload, and how
signing works. Users do not need it.

Contents:

- [What a release is](#what-a-release-is)
- [The download site](#the-download-site)
- [Cut a release](#cut-a-release)
- [What to upload](#what-to-upload)
- [Signing](#signing)
- [The source bundle](#the-source-bundle)
- [Variants and processor types](#variants-and-processor-types)
- [The starter pack](#the-starter-pack)
- [Checklist](#checklist)
- [Player builds go with a server release](#player-builds-go-with-a-server-release)
- [Releasing the Mac player](#releasing-the-mac-player)
- [Releasing the Windows player](#releasing-the-windows-player)
- [Signing the Windows builds](#signing-the-windows-builds)

## What a release is

One folder. `tools/release-server.sh` makes it; `./krevon-server` installs
from it.

| File | What it is |
|---|---|
| `manifest.json` | Version, build (commit), database schema version, date, and for every other file its name, size and SHA-256. Also the least script version that can install it, and a short "what's new". Written with one key per line, because the script reads it with `sed`: a user's machine may have no JSON program. |
| `manifest.json.sig` | The manifest's signature, when you sign (see [Signing](#signing)). |
| `krevon-server-<version>-amd64.tar.gz` | The image: `docker save`, compressed with gzip. About 600 MB; about 2 GB once loaded. |
| `krevon-server-<version>-kit.tar.gz` | The installer kit: `krevon-server`, its helper, the Compose files, `.env.example`, the documentation and the licence texts. Under 200 KB. This is the one thing a new user downloads by hand. |
| `krevon-server-<version>-source.tar` | The source bundle: the source of everything in the image. Around 2 GB. |
| `SOURCE-BUNDLE-README.txt` | A copy of the bundle's README, so that what is and is not in it can be read without downloading it. |
| `krevon-starter-pack-<pack version>.zip` | The starter pack: an optional download of ready-made channel logos (see [The starter pack](#the-starter-pack)). About 270 KB. Its version number is the pack's own, not the server's. |
| `SHA256SUMS` | Checksums of all of the above, for people who check by hand. |

Why gzip and not zstd: `docker load` unpacks gzip by itself on every Docker
version, so a user needs nothing installed. zstd would make the file about a
fifth smaller, but Docker reads it only from version 23, and older NAS
systems ship older ones.

Why a kit and not a self-contained script: the Compose file and `.env.example`
are files a user reads and overrides, the documentation should be on the
machine that may have no internet, and an update replaces all of them
together with the image they belong to (and puts them back together if the
update is undone). The kit is still one small download.

## The download site

Krevon's download site is https://downloads.krevon.tv, and the download page
people read is https://krevon.tv/download/. Both are set in two places:

1. `install/release-source.conf`: `RELEASE_URL=https://downloads.krevon.tv`
   (`https`, no trailing slash). The script installs and updates from
   `<RELEASE_URL>/latest` and, for a named version, `<RELEASE_URL>/<version>`.
2. `docs/install-master.md`: the line that starts `Download page:` names the
   download page.

If either address ever changes, change both together. Both files travel in
the installer kit, so every kit made after the change knows where to look.

The site's layout: `/<version>/` for every server release, `/latest/` for
the current one, `/mac/<version>/` and `/windows/<number>/` for the player
builds, and `/players/` for the signed list of newer player fixes.

The same address serves the players: every server image reads
`RELEASE_URL` from its own copy of `install/release-source.conf` and fetches the Mac and Windows builds its
release names from `<RELEASE_URL>/mac/` and `<RELEASE_URL>/windows/` (see
[Player builds go with a server release](#player-builds-go-with-a-server-release)).
It also reads `<RELEASE_URL>/latest/manifest.json` once a day, to tell its
owner when a newer Krevon exists.

Krevon's own OpenSubtitles API key is built in: `APP_API_KEY` in
`krevon/subtitle_fetch.py`. OpenSubtitles' terms for integrators (read
2026-12-03) allow one key per application and say an application must not
make its users create a key, so owners only sign in with their own
OpenSubtitles account (a free one is enough); an owner may still enter a key
of their own. If the key is ever replaced, change it there. (The API guide
also invites developers to tell OpenSubtitles about a released application.
That is a request, not one of the terms, and Krevon does not do it.)

## Cut a release

On a Linux machine with Docker (x86_64 for the `amd64` image):

1. Name the player builds that go with this release:
   `tools/pin-client-builds.py --mac <Mac release folder> --windows <Windows release folder>`
   (see [Player builds go with a server release](#player-builds-go-with-a-server-release)).
   Set the version in `krevon/__init__.py` (`__version__`), add the
   `CHANGELOG.md` entry, commit all three.
2. Run the tool from that commit, with a clean tree:

   ```sh
   tools/release-server.sh 1.2.0 --sign /path/to/release-key.pem
   ```

   It refuses if the version you give is not the one in
   `krevon/__init__.py`, and if tracked files have uncommitted changes. It
   does not stamp the version itself.

What it does:

1. Exports the commit (`git archive`) and builds the image from that export,
   never from the working folder.
2. Checks that the image carries its licence texts: `LICENSE`, `NOTICE`,
   `THIRD_PARTY_NOTICES.md`, `SOURCE.md`, and each Debian package's
   `copyright` file.
3. Exports the image, makes the kit and the starter pack, writes the
   manifest.
4. Runs the first-run test, `tests/installer/smoke.sh`, against the release
   folder it just made: a throw-away server installed **from that folder**
   (`docker load`, no build), the setup wizard, a station, a schedule, "what
   is on now", and not one WARNING or ERROR in the log. This is the same test
   CI runs. If it fails, the tool stops and the release must not be
   published.
5. Collects the source bundle (the long step: about 10 minutes and 2 GB).
6. Signs the manifest and writes `SHA256SUMS`.

The result is `dist/krevon-server-1.2.0/`. The tool uploads nothing and
touches no running server: its test server has its own names
(`krevon-release-smoke`) and listens on `127.0.0.1:7996` only.

It is safe to run again. The image is exported again only if it changed, and
source files already fetched are kept.

`--skip-source-bundle` and `--skip-smoke` exist for test runs. A release made
with either is not for publishing, and the tool says so. Once
`install/release-signing-key.pem` holds the public key, the tool refuses to
build without `--sign`; `--unsigned-test` builds anyway, as a test run that
is not for publishing.

## What to upload

Copy the files in `dist/krevon-server-<version>/` (not the `.work` folder
inside it) to two places on the download site:

- `<site>/<version>/`: kept for good.
- `<site>/latest/`: replaced by each release. This is what `./krevon-server
  install` and `update` use when no version is named.

Upload `latest/manifest.json` last, after the files it names: a user who
updates in the middle of an upload then still sees the old release whole.

Link the kit from the download page. Then tag the release on the public
repository, the one people clone (Linux TVs update to that tag), on its
commit for this release, and push the tag: `git tag v1.0.0` for the first
release, `git tag v<version>` after that.

The site needs nothing but static files over HTTPS. Support for range
requests (every ordinary web server has it) lets an interrupted download
continue.

## Signing

A checksum that comes from the same place as the file only shows that the
file arrived whole. A signature shows that the release is yours.

How it works: the release tool signs `manifest.json` with a private key
(`openssl dgst -sha256 -sign`), and the script checks the signature with the
public half, which ships with it in `install/release-signing-key.pem`. The
manifest carries the checksum of every other file, so one signature covers
the whole release. `openssl` was chosen because it is on practically every
Linux machine and on macOS already; nothing needs installing on either side.

The key exists (made 2026-11-28); its public half is in
`install/release-signing-key.pem`. The private half is kept by the
publisher, never in the repository or on the download site. Without a
public key in that file, the script would check checksums only and say so
in one line.

How the key was made, for the record (and for a new one, should it ever be
replaced):

```sh
openssl ecparam -name prime256v1 -genkey -noout -out krevon-release-key.pem
openssl pkey -in krevon-release-key.pem -pubout
```

- Keep `krevon-release-key.pem` out of the repository and off the download
  site. Whoever has it can publish a release your users' machines accept.
  Keep a copy somewhere safe: without it you cannot sign, and users would
  have to be told to trust a new key.
- Paste the output of the second command (the block from
  `-----BEGIN PUBLIC KEY-----` to `-----END PUBLIC KEY-----`) into
  `install/release-signing-key.pem`, below the comment, and commit it.

From the first kit that carries the public key:

- the script refuses a release whose manifest is not signed with it, unless
  the person installing adds `--insecure-unsigned`;
- `tools/release-server.sh --sign <key>` checks its own signature against the
  public key in the commit, and stops if they do not belong together.

A limit to know: the public key reaches a user inside the kit, and the first
kit comes from the same site as everything else. Signing protects every
later update, and anyone who got the kit another way. It does not protect a
first download from a site that has been taken over.

## The source bundle

The image contains GPL and LGPL software (FFmpeg, mpv, x264, glibc and much
more). Distributing the image means being able to supply the source of
exactly those versions, without counting on Debian or the Python package
index still having them years later. `tools/source-bundle.sh` collects it
when the release is made, in throw-away containers made from the image
itself:

- **Debian**: the source package of every installed package at the installed
  version, from Debian's archive; versions the archive has replaced since come
  from `snapshot.debian.org`, which keeps every version.
- **Python**: the source distribution of every installed package from the
  package index, checked against its SHA-256. For a package that publishes
  none, the wheel is kept and the README says so.
- **CPython**: the interpreter's source from python.org (the base image
  builds Python itself; it is not a Debian package there).
- **Krevon**: the commit's source.
- **Licence texts**, and `COMPONENTS.tsv`: every component with version,
  licence and file.

What it cannot do, and says in the bundle's `README.txt`: some Python wheels
carry ready-built libraries inside them (`opencv-python` FFmpeg, Qt and
others; `numpy` and `pillow` maths and image libraries). The bundle has those packages' own source and build
recipes, but not the source of the embedded libraries, and their exact
versions are not recorded in a wheel. Read that section before each release.
`SOURCE.md`, which ships in the image and the kit, makes the offer that
covers the gap: source on request, for at least three years.

If a download fails, the tool ends with "INCOMPLETE" and the README lists
what is missing. Run it again: it fetches only what is not there yet.

Keep each release's bundle available for at least three years after the last
release that shipped that build.

## Variants and processor types

- **Speech-to-text.** The published image is built with
  `KREVON_TRANSCRIPTS=off`. `KREVON_TRANSCRIPTS=cpu tools/release-server.sh
  <version>` makes a variant, named `…-transcripts-cpu-…`, in its own folder.
  The script does not choose between variants; a user who wants transcripts
  builds from source (`./krevon-server install --build` with
  `KREVON_TRANSCRIPTS` set in `.env`).
- **arm64.** The tool builds for the machine it runs on. For the ARM image,
  run it for the same commit on a 64-bit ARM Linux machine with Docker
  (`--skip-source-bundle` there: the source bundle comes from the x86_64
  run), then add that image to the x86_64 release folder before signing:
  `tools/add-release-image.py <x86_64 release folder> <arm64 release folder>`.
  It refuses two different builds and removes any signature (sign after it).
  Build both the same day and compare the two images' Debian packages
  (`docker run --rm --entrypoint dpkg-query <image> -W`): the source bundle
  covers both only when the versions match.

## The starter pack

The starter pack is a small zip of the author's own pictures, today eight
channel logos, for people to use on their own channels as they wish. It is
an **optional download from the site** and a plain zip a person unpacks:
it is not in the server image, no server fetches or reads it, and it makes
no channels.

Its source is the folder `starter-pack/` in the repository:

| Path | What it is |
|---|---|
| `pack.json` | The pack's name and version. |
| `README.md` | What the person reads after unpacking the zip. Keep its table in step with the pictures. |
| `logos/<file>` | The channel logos. Another folder of pictures can sit beside it. |

`tools/build-starter-pack.py` checks the folder (only `pack.json` and
`README.md` at the top, only pictures in the folders, plain file names) and
writes `krevon-starter-pack-<version>.zip`. The same source always gives
the same bytes, and the tool needs nothing but Python. `tools/release-server.sh`
runs it, puts the zip into the release folder, and records its name, size
and SHA-256 in `manifest.json` (`starter_pack_file`, `starter_pack_size`,
`starter_pack_sha256`) and in `SHA256SUMS`. To build it by hand:

```
python3 tools/build-starter-pack.py            # writes dist/krevon-starter-pack-<version>.zip
```

When the pack's content changes, raise `version` in `pack.json`.

Only pictures you made or may give away belong in the pack: no logo that
imitates a real network's, and nothing from anyone's library.

## Checklist

1. `krevon/client_builds.json` names this release's Mac and Windows builds
   (`tools/pin-client-builds.py`), and those builds are uploaded under
   `<site>/mac/<version>/` and `<site>/windows/<number>/`.
   `__version__` and `CHANGELOG.md` updated and committed; tests green.
2. `tools/release-server.sh <version> --sign <key>` ends with "Release folder
   ready" and without "INCOMPLETE".
3. Read `SOURCE-BUNDLE-README.txt`, section "WHAT IS NOT HERE".
4. Upload to `<site>/<version>/` and `<site>/latest/`, the manifest last.
   Link the starter pack zip from the download page as an optional extra.
5. From another machine: `./krevon-server update --check` shows the new
   version.
6. `git tag v<version>` on the public repository's commit for this release,
   and push the tag.
7. Keep the release folder, bundle included, for three years.

## The Mac and Windows server apps

The same release also ships as apps for people who run their server on a
Mac or a Windows PC ([install-server-app.md](install-server-app.md)). They
carry the server's code at the release's commit, their own Python and tools,
and everything optional (the printed Guide's Pango, picture subtitles,
Whisper).

| File | Made by | Notes |
|---|---|---|
| `Krevon-Server-<version>-mac-apple-silicon.pkg` | `Server/release-server-app.sh` (krevon-apple) | Apple silicon only. An installer package (Developer ID Installer), notarized and stapled, the app inside too. |
| `Krevon-Server-<version>-mac-intel.pkg` | the same | Intel only; refuses to run under Rosetta. Each package refuses the other kind of Mac and names the right download. |
| `Krevon-Server-Setup-<version>.exe` | `windows/server/stage.sh`, then `build.ps1` on Windows | About 300 MB. |
| `Krevon-Server-<version>-mac-source.tar` | `Server/release-server-app.sh`, beside the packages | The source of what the Mac apps carry beyond Krevon's code: FFmpeg (built with x264, so GPL), mpv, Pango, Tesseract, their libraries, CPython. About 230 MB. |
| `Krevon-Server-<version>-windows-source.tar` | `windows/server/collect-sources.sh <version>` | The same for the Windows app: the FFmpeg build recipe (BtbN's at its tag, and `windows/server/ffmpeg-build.sh`, which builds it without the DVD libraries), FFmpeg and every library that build enables at their pinned commits, MSYS2's source packages for Pango and Tesseract, CPython. Its `NOT-COLLECTED.txt` lists what it could not fetch; read it before uploading. |

**Mac.** On a Mac with the Developer ID and the notarytool profile:

1. Once per architecture, when their versions change: `build-tools.sh`,
   `build-pango.sh`, `build-tesseract.sh` and `build-python.sh`, each with
   `KREVON_ARCH=arm64` and again with `KREVON_ARCH=x86_64`.
2. `Server/release-server-app.sh <version> <build>`. It builds both apps from
   the server code checkout's `HEAD` (`KREVON_CODE_REPO`, else the path in `Server/code-repo.local`; check out the release's tag first),
   notarizes them, wraps each in an installer package (signed with the
   Developer ID Installer certificate), notarizes those, and writes
   `build/release/<version>/` with a `SHA256SUMS`. An installer, not a disk
   image: an app the Installer puts in Applications opens without macOS's
   "downloaded from the Internet" question, and an update quits the running
   server and starts the new one.

**Windows.** First the FFmpeg it carries, once per FFmpeg change:
`windows/server/ffmpeg-build.sh <folder>` on a Linux machine with Docker
(an hour or two the first time), then put the zip it makes in
`KREVON_WIN_SOURCES` and its checksum in `versions.txt`. Then
`windows/server/stage.sh <folder> v<version>` on a Mac or Linux
machine, copy the folder to a Windows PC with Inno Setup, and there run
`build.ps1 -Version <version> -Release`. The installer is in `dist\`,
signed, with every program file in it ([Signing the Windows
builds](#signing-the-windows-builds)); `-Release` stops a build that would
not be.

**Before uploading,** install each on a clean machine: the Apple-silicon app
on an Apple-silicon Mac, the Intel app on an Intel Mac, the installer on
Windows, and update an earlier install with it (settings and library stay).

**Upload** the three installers and the two source files to the download
page next to the Docker files of the same version. The apps don't update themselves: a server app's portal
says when a newer version exists (from `<RELEASE_URL>/latest/manifest.json`)
and its owner downloads and installs it over the old one.

## Player builds go with a server release

Players update only when their server has an update to give them (decision
2026-11-30). A household's Macs and Windows TVs get the builds their
**server release names**, in `krevon/client_builds.json`, or a newer fix
from [Krevon's player list](#player-fixes-between-server-releases); Linux
TVs move to their server's own version.

The file is part of the server's code, so the release's signature covers
it. Each entry pins one build by version, number and the SHA-256 of its
manifest:

```json
{"format": 1,
 "mac":     {"version": "1.2.0", "build": 10200, "manifest_sha256": "…"},
 "windows": {"version": "1.0.0", "number": 1856, "manifest_sha256": "…"}}
```

`tools/pin-client-builds.py --mac <folder> --windows <folder>` writes it
from the release folders the two player releases make (`--no-mac` /
`--no-windows` name none). Upload those builds to the site **before** the
server release: a server fetches them as soon as it runs the new version.

After an owner updates their server, it fetches the named builds (once a
day at most, and on **Check now** under **Server → Features → Player
updates**), checks them, offers them, and the players install them that
night. After `./krevon-server rollback` the server offers its older
release's builds again; a player that already updated keeps its newer
build, which is why Krevon never breaks compatibility in either direction.

Servers never update themselves. A server tells its owner when a newer
Krevon exists: a banner on every admin page of the portal, and a notice on
every TV when its Guide or Settings opens, until someone dismisses it there
(`krevon/server_update_check.py`).

### Player fixes between server releases

A player-only fix doesn't need a server release (2026-12-03). The release
site carries one signed list, `<site>/players/channel.json`, naming the
newest Mac and Windows player builds and the oldest server version each
works with (`krevon/player_channel.py`). A server reads it with its daily
player check and offers its players the list's build when the list is
signed with the release key, is no older than the last one it saw, names a
server version no newer than its own, and the build is newer than the one
its release names. The server itself doesn't change, and the owner can
switch this off (**Server → Features → Player updates → Newer player
fixes**).

To ship one:

1. Build and upload the player as for a release (`<site>/mac/<version>/`,
   `<site>/windows/<number>/`).
2. On the Mac with the release key:
   `tools/player-list.py --min-server <oldest server it works with> --sign ~/.krevon-release/krevon-release-key.pem --out <folder> --windows <folder> [--mac <folder>] --from <the current channel.json>`
   (`--from` keeps the other platform's entry).
3. Upload `<folder>/players/channel.json` to `<site>/players/channel.json`.

Servers pick it up within a day (or on **Check now**), and their players
install it the night after. Give `--min-server` the oldest server version
the build was actually tested with; older servers keep their release's
build. Fold the fix into `client_builds.json` with the next server release.

## Releasing the Mac player

The Mac player lives in its own repository. Its updates reach users through
their own Krevon server, never straight from the internet (decision
2026-11-28): each server fetches the Mac build its release names from the
release site, checks it, and hands it to its paired Macs with the Sparkle
feed it builds itself (`krevon/mac_update_relay.py`). So a Mac on a network
without internet still updates once its server has the file, and nobody but
a household's own Macs can download a build from that household's server.

### What a Mac release is

One folder, `installer/build/release/krevon-mac-<version>/` in the Mac
repository. The player ships as two builds, Apple silicon and Intel
(2026-12-02; one universal app before that):

| File | What it is |
|---|---|
| `manifest.json` | Format 1. Version, build number (Sparkle's `CFBundleVersion`), `flavor` (always `plain`), release date, minimum macOS, "what's new". The top-level `update_*` and `installer_*` fields are the Apple silicon build (name, size, SHA-256, and the update's Sparkle EdDSA signature), marked `"update_arch": "arm64"`; the Intel build's are under `"intel"`. Everything a server needs to check the files and to write the feed items. |
| `KrevonPlayer-<version>-arm64.zip` | Apple silicon: the update, the notarized, stapled app. Sparkle checks its EdDSA signature against the key built into the app before installing it. |
| `KrevonPlayer-<version>-arm64.pkg` | Apple silicon: the first-install package, notarized. |
| `KrevonPlayer-<version>-intel.zip` | Intel: the update. |
| `KrevonPlayer-<version>-intel.pkg` | Intel: the first-install package. |
| `SHA256SUMS` | Checksums of the above, for checking by hand. |

Each Mac reads its own feed from its server. The Apple silicon build reads
`/updates/appcast.xml`, which every universal build before the split also
read; its item says it needs arm64, so an Intel Mac still on a universal
build never installs it. The Intel build reads `/updates/appcast-intel.xml`.
A manifest with no `update_arch` is a universal build, offered on both
feeds. Every binary in each app is its one architecture only
(`installer/build-pkg.sh` checks it), and the Intel app refuses to run under
Rosetta on Apple silicon.

### Cut a release

In the Mac repository, on a Mac with the Developer ID certificates and the
Sparkle signing key in its Keychain:

```sh
installer/release.sh 1.2.0 --release-only
```

It builds, notarizes and signs, and makes the folder with
`installer/make-mac-release.sh`. It uploads nothing and says where each file
goes. Without `--release-only` it also deploys the build to your own master
(`KREVON_PROD_SSH`, `KREVON_PROD_SSH_KEY`), as it always has. Release notes:
`KREVON_WHATS_NEW=<text file>`.

Only the public build ever goes into the folder. `make-mac-release.sh`
refuses a file whose name says `personal`, and where
`installer/check-plain-build.sh` exists every file must pass it.

### What to upload

Copy the folder's files to `<site>/mac/<version>/`, kept for good. Servers
download from here; `manifest.json` must stay byte for byte the file
`tools/pin-client-builds.py` read. Then name the build in the next server
release.

Range requests (every ordinary web server has them) let a server continue an
interrupted download the next day.

### How a server takes it

Once a day at most, and when an admin presses **Check now** under
**Server → Features → Player updates**, a server with a release location
looks at the Mac build its release names. When it does not hold it yet, it
reads `<site>/mac/<version>/manifest.json`, checks that it is the manifest
the release names (SHA-256), downloads the update and the installer
(continuing a partial download), checks size and SHA-256 against the
manifest, and only then offers it. It keeps that build and one other and
removes older ones. A manifest whose `flavor` is not `plain` is never
downloaded. Failures are one INFO line in the log and a new try the next
day. A server whose `RELEASE_URL` was emptied contacts nothing.

### Your own builds

A server whose `runtime/updates/` holds an `appcast.xml` placed there by hand
offers exactly those files and relays nothing (`mac_updates.source` is
`"auto"` by default, which means just that). This is how a build with
private add-ons reaches its owner's Macs and nobody else's: `release.sh`
deploys it to the owner's master only, and that master never offers a public
build over it. To make the choice explicit on such a master, add one line to
its `main_config.json`:

```json
"mac_updates": {"source": "local"},
```

`release.sh` writes the feed with enclosure addresses relative to the feed,
so each Mac downloads from the server address it already uses.

### Macs from before 28 November 2026

Their app does not send its pairing token on update requests. A master that
requires paired TVs (the default for a new install) refuses their update
check, so the next version goes on such a Mac once by hand. A master that
still has `"require_paired_players": false` serves them as before: deploy the
new Mac build while that is so, let the Macs take it, then require pairing.

### Mac checklist

1. `installer/release.sh <version> --release-only` ends with "Mac release
   folder ready".
2. Upload `mac/<version>/`.
3. Name it in the next server release (`tools/pin-client-builds.py --mac`).
4. On a server running that release: **Check now** offers the version.
5. On a paired Mac: **Settings → Software Update → Check for updates** finds
   it.

## Releasing the Windows player

The Windows player is built on a Windows machine from the same code as
every other release, with `packaging/krevon-player.spec` (PyInstaller) and
`packaging/krevon-player.iss` (Inno Setup). The build machine's Python environment
(its `Scripts` folder) holds what the spec bundles beside the program:
`libmpv-2.dll` from `windows/server/mpv-build.sh`, the FFmpeg DLLs from the
`ffmpeg-build.sh` zip it was built against, and their licence texts as
`mpv-LICENSE.txt` and `FFmpeg-LICENSE.txt`. Their source is the server's
`Krevon-Server-<version>-windows-source.tar`; link it from the player's
download as well.

To build it: run PyInstaller with `packaging/krevon-player.spec`, then Inno
Setup with `packaging/krevon-player.iss`, signing the program files and
Setup as described in [Signing the Windows builds](#signing-the-windows-builds).
Then write its manifest, one line of JSON:
`{"product": "krevon-windows-player", "version", "number", "build", "file", "size", "sha256"}`
(`version` from `krevon/__init__.py`, `number` the commit count
`git rev-list --count HEAD`, `build` the short commit hash, then the
installer's file name, its size in bytes and its SHA-256), sign that text with the release key
(`openssl dgst -sha256 -sign <release key> -out manifest.sig manifest.json`),
and write `latest.json` (`{"manifest": "<text>", "signature": "<base64 of manifest.sig>"}`)
beside the installer.

Upload both to `<site>/windows/<number>/`, then name the build in the next
server release (`tools/pin-client-builds.py --windows <folder>`). A server
running that release fetches `latest.json`, checks the signature and that
the manifest is the one the release names, downloads the installer, checks
its size and SHA-256, and offers it at `/updates/windows/`
(`krevon/windows_update_relay.py`). The TV checks the signature and checksum
again before installing, and the updater checks both once more as SYSTEM.

A server whose `runtime/updates/windows/` holds a `latest.json` placed there
by hand offers exactly that (`windows_updates.source` `"auto"`, the
default); copy `latest.json` and the installer there to try a build on your
own master.

## Signing the Windows builds

Every Windows release is signed with Krevon's certificate: Setup, its
uninstaller, and every program file inside (`.exe`, `.dll`, `.pyd`) that its
maker didn't sign already. Unsigned, Windows shows "Windows protected your
PC" for each new version, and Windows 11's Smart App Control, on by default
on many new PCs, blocks the app outright; it checks each program file it
loads, not just Setup.

The certificate comes from Azure Artifact Signing (an Azure subscription,
an Artifact Signing account and a Public Trust certificate profile, after
Microsoft has checked the owner's identity). The certificates last three
days; each signature is timestamped, so it stays good after that.

`windows/sign.ps1` signs. The server's `build.ps1` and the player build run it
on the program files and hand it to Inno Setup for Setup and the
uninstaller. It reads the build machine's
`%USERPROFILE%\.krevon-signing\signing.json`, which nothing in the
repository holds. Without that file a build is unsigned and says so, and a
`-Release` / `--release` build stops.

**Setting up a build machine** (once, as an administrator), with
`windows/signing-setup.ps1`. It fetches `signtool` and the Artifact Signing
library from nuget.org (with `-Azure`, also the .NET runtime that library
needs, checked to be signed by Microsoft) and writes `signing.json`:

- To try the builds before the real certificate exists:
  `signing-setup.ps1 -Test`. Everything is signed with a throwaway
  certificate that Windows doesn't trust (and nothing makes it trusted).
  `signing-setup.ps1 -RemoveTest` removes it again.
- For the real certificate: in Azure, a service principal (an app
  registration with a client secret) with the role **Artifact Signing
  Certificate Profile Signer** on the certificate profile, and nothing else.
  Then pipe its secret in, so it is never on a command line:
  `<secret> | signing-setup.ps1 -Azure -TenantId <tenant> -ClientId <app> -Publisher "<name on the certificate>"`.
  It is stored encrypted for that machine (`client-secret.bin`, readable by
  the build user and administrators). Defaults: account `krevonsigning`,
  profile `KrevonPublic`, endpoint `https://eus.codesigning.azure.net`
  (`-Account`, `-CertificateProfile`, `-Endpoint`).

After a build, `sign.ps1` has checked each file it signed: signed,
timestamped, valid, and by the publisher `signing.json` names.

Sign in the build user's desktop session, not over SSH: from an SSH session
(a key sign-in) Azure signing fails with "Access is denied" (2026-12-03).
So run the player build and the server's `build.ps1` at the PC, or through
a one-off scheduled task in the signed-in session.

Signed is not the same as known: SmartScreen still shows "Windows
protected your PC" until the publisher has a download history (seen on the
first signed builds, 2026-12-03; the admin prompt already said "Verified
publisher"). So with the first signed release:

- change the "not signed yet" notes in `docs/install-windows-player.md`,
  `docs/install-server-app.md` and the site's download page to say Windows
  may still warn about a new app, that **More info** must name the
  publisher on the certificate, then **Run anyway**; drop them once the
  warnings stop;
- don't count on submitting the installers to Microsoft: the form
  (microsoft.com/wdsi/filesubmission, as a software developer) takes files
  up to 50 MB only, and Krevon's are 250–300 MB, already compressed, with no
  way to submit a link (checked at the 1.0.0 launch, 2026-12-06). The
  warning fades as the signed installers build a download history.
