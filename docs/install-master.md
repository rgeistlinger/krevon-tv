# Installing the server with Docker

The **server** (these guides also call it the **master**) scans your media, builds the
schedules, serves the admin portal and streams video to the TVs. There is one
master per household. It runs in a Docker container.

One script, `./krevon-server`, installs it, updates it and checks it. This
page starts with the script. The same steps by hand, with `docker compose`,
are further down.

This page covers a generic Linux host and a Synology-style NAS. When the
master is running, continue with [install-player.md](install-player.md).

Contents:

- [What you need](#what-you-need)
- [Install: download and run](#install-download-and-run)
- [Install from a release you already have (offline)](#install-from-a-release-you-already-have-offline)
- [Install by building from source](#install-by-building-from-source)
- [What the installer asks and checks](#what-the-installer-asks-and-checks)
- [Everyday commands](#everyday-commands)
- [When something is wrong: doctor](#when-something-is-wrong-doctor)
- [Upgrading](#upgrading)
- [Going back to an older version](#going-back-to-an-older-version)
- [Uninstalling](#uninstalling)
- [By hand, with docker compose](#by-hand-with-docker-compose)
- [`.env` variables](#env-variables)
- [Host networking](#host-networking)
- [Two servers on one host](#two-servers-on-one-host)
- [First start and the setup wizard](#first-start-and-the-setup-wizard)
- [Running the container as your own user](#running-the-container-as-your-own-user)
- [Synology-style NAS](#synology-style-nas)
- [Optional: NVIDIA GPU](#optional-nvidia-gpu)
- [Backups and restore](#backups-and-restore)
- [Where data lives](#where-data-lives)

## What you need

- A Linux machine or NAS with a 64-bit processor, Intel/AMD (x86_64) or
  ARM (aarch64), with Docker Engine and
  the Docker Compose plugin (`docker compose`, version 2). The script checks
  both and says how to get what is missing. macOS and Windows are not
  supported as Docker hosts for this script; see
  [Host networking](#host-networking). On a Mac or a Windows PC, use the
  Krevon Server app instead: see [install-server-app.md](install-server-app.md).
- On ARM: a 64-bit system (on a Raspberry Pi, the 64-bit Raspberry Pi OS)
  and 4 GB of memory or more, so a Raspberry Pi 5 with 4 or 8 GB. The ARM
  image passes the same release test as the Intel one; it has not run on a
  real Raspberry Pi yet.
- About 4 GB of free disk space where Docker keeps its data, for the image.
- A folder of media that the host can read. See
  [first-channel.md](first-channel.md) for the layout.
- TCP port 7979 free on the host, or another port of your choice.
- A browser on a device on the same home network (LAN) for the setup wizard.

You do not need git, and you do not need to build anything, to install a
release. Building from source needs the source and an internet connection.

## Install: download and run

Krevon is published as **releases**. A release has a ready-built image, so
nothing is built on your machine and nothing is fetched from Docker Hub or
any package site: the release folder is the only place contacted.

Download page: https://krevon.tv/download/

The release folders themselves are at https://downloads.krevon.tv: the
current release in `latest/`, every release in a folder named after its
version. A release folder you already have, or a build from source, also
work: see the next two sections.

The whole install is:

1. Download the **installer kit**, `krevon-server-<version>-kit.tar.gz`, from
   the download page. It is small: the script, the Compose file, the
   documentation. Unpack it where the server should live. The server keeps
   its database and settings in that folder by default, so pick a permanent
   place, such as your home folder, not Downloads.

   ```sh
   cd ~
   tar -xzf ~/Downloads/krevon-server-<version>-kit.tar.gz
   cd ~/krevon
   ```

   If you saved the kit somewhere else, use that path in the `tar` line.

2. Run the installer.

   ```sh
   ./krevon-server install
   ```

   It checks the machine, asks a few questions
   ([below](#what-the-installer-asks-and-checks)), downloads the release's
   image from https://downloads.krevon.tv, checks it, loads it into Docker, starts the server and waits until
   it answers. Then it prints the address to open.

3. Open that address in a browser and follow
   [First start and the setup wizard](#first-start-and-the-setup-wizard).

What "checks it" means: the release's `manifest.json` lists every file with
its size and SHA-256 checksum. A file that does not match is deleted and
nothing is installed. A download that was cut off continues where it stopped
when you run the command again. The script also checks the manifest's
signature against Krevon's release key, which ships with it, and refuses a
release that is not signed with that key.

## Install from a release you already have (offline)

A release is a folder. If you have it on a disk, a USB stick or a network
share, the server installs from there with no internet connection at all.

```sh
tar -xzf /media/usb/krevon-release/krevon-server-<version>-kit.tar.gz
cd krevon
./krevon-server install --from /media/usb/krevon-release
```

`--from` takes a folder or an `https://` address. The folder must hold the
release as it was published: `manifest.json`, the image file
`krevon-server-<version>-amd64.tar.gz`, and the kit.

If all you have is the image file, `--image <file>` loads it. With no
manifest beside it the file cannot be checked, and the script says so.

## Install by building from source

The image can also be built on your machine from Krevon's source. This is
the way for a processor type no release has an image for, for a build with
speech-to-text transcripts, and for anyone who wants to build what they run.
The build downloads from Docker Hub, Debian and the Python package index,
about 1 GB, and takes a few minutes.

```sh
git clone https://github.com/rgeistlinger/krevon-tv krevon
cd krevon
./krevon-server install --build
```

Instead of `git clone`, you can unpack the source that comes with every
release: the file `krevon/krevon-<version>-<build>.tar.gz` inside the
release's source bundle.

## What the installer asks and checks

It **checks**, and stops with the fix if something is missing:

- Docker is installed, running, and your user may use it. If not, it says
  how: run the script with `sudo`, or add your user to the `docker` group.
  The script never calls `sudo` itself.
- Docker Compose version 2 is there (not the old `docker-compose` 1).
- The processor type is supported, and there is enough free disk space.
- No other Krevon server is installed on this machine under the same names.
  It never replaces one; see [Two servers on one host](#two-servers-on-one-host).
- The port is free.

It **asks**, each with a default you can accept with Enter:

| Question | Default | Notes |
|---|---|---|
| Media folder | none | Must exist and be readable. The script shows how many video and music files it sees there, so a wrong path is obvious. A folder with no media in it is only accepted if you say so. |
| Data folder | the folder the script is in | Where `confs/`, `logos/` and `runtime/` go: settings, the database, backups. |
| Port | 7979 | Checked to be free. |
| Time zone | this machine's | Schedules run on the server's clock. |
| Run as | you | See [Running the container as your own user](#running-the-container-as-your-own-user). On a Synology-style NAS the default is root. |

Then it writes `.env`. If there is one already it shows the lines that would
change, asks, and keeps the old file in `.krevon-server/env-backups/`.

Speech-to-text transcripts are off; the installer does not ask. To turn them
on later, see [optional-services.md](optional-services.md).

Every answer can be given as an option, and `--yes` takes the defaults
without asking:

```sh
./krevon-server install --yes --media-dir /srv/media --timezone Europe/Berlin
```

`./krevon-server help` lists every option. Running `install` again is safe:
it keeps your answers, changes nothing that is already right and does not
restart a server that is running the right version.

When the server is up, the installer also asks the server itself what it
sees: how many media files are in its media folder, and whether it can write
to its data folders. A mismatch is reported with the fix.

## Everyday commands

All run from the folder the script is in.

| Command | What it does |
|---|---|
| `./krevon-server status` | Running and healthy? Version and build, the address to open, disk used, last database backup |
| `./krevon-server update` | Get the new version, restart, check; goes back by itself if the new one fails. See [Upgrading](#upgrading). |
| `./krevon-server doctor` | Check everything and say how to fix what is wrong |
| `./krevon-server logs` | Follow the log. `--errors` shows only warnings and errors. |
| `./krevon-server start`, `stop`, `restart` | What they say. `restart` also applies a changed `.env`. |
| `./krevon-server backup` | Take a database snapshot now. See [Backups and restore](#backups-and-restore). |
| `./krevon-server rollback` | Go back to the version from before the last update |
| `./krevon-server uninstall` | Remove the container and the image. See [Uninstalling](#uninstalling). |
| `./krevon-server compose ...` | Run `docker compose` for this install, with the right folder, project and files |

The script keeps its own notes in `.krevon-server/` beside it: logs of
installs and updates, downloads in progress, and copies of `.env` from
before it changed the file.

The server also writes its log to `runtime/krevon.log` (rotated at 5 MB, five
old files kept).

## When something is wrong: doctor

```sh
./krevon-server doctor
```

It changes nothing. It checks, with a line for each: Docker and Compose, disk
space, the settings in `.env`, the media folder on the host, the container's
state (stopped, restarting in a loop), the health check, whether the port
answers from the host, the media folder **as the server sees it** (how many
files), whether the server can write to its data folders, the time zone
inside and outside the container, a database that a newer Krevon has used,
the warnings and errors in the log from the last 24 hours grouped by kind
with what each usually means, and whether the running server is the version
that was installed.

Each finding marked `[XX]` or `[!!]` comes with what to do. The last line is
either **Everything looks fine** or **N things need attention**, and the
command's exit code says the same (0 or 1).

## Upgrading

```sh
./krevon-server update              # from the download location
./krevon-server update --check      # only say whether there is a newer version
./krevon-server update --from /media/usb/krevon-release
./krevon-server update --build      # a build-from-source install: git pull, rebuild
```

The server never updates itself: you choose when. Once a day it looks
whether a newer Krevon exists, and when one does, every admin page of the
portal shows a banner with what is new, and every TV shows a notice when its
Guide or Settings opens until someone dismisses it there.

With no option the script uses the download location set in
`install/release-source.conf`, https://downloads.krevon.tv. `--from` and
`--build` work as well, as for an install.

`update --build` needs a git checkout. For a source folder that was unpacked
from an archive, give it the newer source archive:
`./krevon-server update --build --archive <file.tar.gz>`.

What an update does, in this order:

1. Looks at the new version and shows what is new. If it is what you already
   run, it stops there and nothing is restarted. A release older than the
   installed one is refused; see
   [Going back to an older version](#going-back-to-an-older-version).
2. Takes a database snapshot (label `preUpdate`). If that fails, the update
   does not start.
3. Keeps the image that is running now, under the name `<image>:previous`.
4. Gets the new version ready **while the server keeps running**: downloads
   and checks the release's image and loads it, or pulls the new source and
   builds it. If this step fails, nothing was stopped, and the script says so.
5. Waits if the server is in the middle of a job that a restart would kill (a
   schedule rebuild, a conversion), then restarts on the new version.
6. Waits until the new version passes its health check and reports the new
   build at `/version`.

If the new version does not come up healthy in time (300 seconds, `--timeout`
changes it), the script **goes back by itself**:

- it saves the new version's log,
- puts the previous image back, and the previous files in the folder (the
  installer kit's files, or the previous commit of the source),
- puts back the database from before the update **if the new version changed
  the database's format** (see below),
- starts the previous version and waits until it is healthy,
- and says what happened and where the logs of the failed attempt are:
  `.krevon-server/logs/update-<date>-<time>/`.

**Why the database is part of going back.** A new version may change the
database when it first starts: new tables, new columns. It takes a snapshot
labelled `preUpgrade` first, and then records its schema version in the
database file. An older Krevon does not open a database with a higher schema
version, because writing to it could damage it. So after a failed update, the
previous version would refuse the database the new version has touched. The
script checks this with the previous version's own code. If the database's
schema version is higher than that code understands, it moves the database
(with its `-wal` and `-shm` files) into `runtime/newer-database-<date>_<time>/`
and puts the newest snapshot taken since the update began in its place: the
`preUpgrade` one, or its own `preUpdate` one. Nothing is deleted. If the new
version did not change the format, the database is left exactly as it is and
nothing is lost.

Your state in `confs/`, `logos/` and `runtime/` is on the host and survives
an update either way.

`http://<master-address>:7979/version` shows the product `version` and the
`build` of the running server.

Three things to know:

- **Shipped default files are restored on every start.** The image carries
  default assets such as `runtime/standby.png`, `runtime/brb.png`,
  `runtime/signoff.mp4`, `runtime/off_air_pattern.mp4` and
  `runtime/guide_audio/`. At each container start, any of those that
  differ from the image are overwritten. To use your own image or video, save
  it under a different file name and point the station at it.
- **Python packages are pinned.** A build from source installs the exact
  versions in `install/constraints-headless.txt`. A rebuild does not upgrade
  them.
- **Build options are kept in `.env`.** A rebuild uses the
  `KREVON_TRANSCRIPTS` value that is there.

The players follow by themselves the next night (or at once with **Update
now** in a TV's Settings): Linux TVs move to the server's version, and Macs
and Windows TVs get the player builds that came with it. Players never get a
version their server does not know, so update the server first. A TV that
has not been updated yet keeps working with the newer server; its log says
that the server runs a newer Krevon. See [install-player.md](install-player.md#updating).

## Going back to an older version

To undo the last update, when the new version runs but you do not want it:

```sh
./krevon-server rollback
```

It does what a failed update does by itself: previous image, previous files,
and, if the newer version changed the database's format, the database from
just before the update. It asks first, because in that case everything that
changed since the update is lost: watch progress, schedule edits, credits.
The newer database is kept in `runtime/newer-database-<date>_<time>/`.

The rule behind this: a database that a newer Krevon has used is not opened
by an older one. Older code writing to a newer database can damage it. So
going back means going back to the database from before the upgrade as well.
This is also why `update` refuses a release older than the installed one
unless you add `--allow-downgrade`.

By hand, for a version further back than the last update:

1. Stop the server: `./krevon-server stop` (or `docker compose down`).
2. Put the older version in place: the older release's image, or the older
   code (for example `git checkout <tag>`).
3. In the folder behind `KREVON_RUNTIME_DIR`, move the database out of the
   way and copy the `preUpgrade` snapshot in its place:

   ```sh
   mkdir newer-database
   mv krevon_fluid.db* newer-database/
   cp backups/krevon_fluid_<date>_<time>_preUpgrade.db krevon_fluid.db
   ```

   `krevon_fluid.db*` also moves `krevon_fluid.db-wal` and
   `krevon_fluid.db-shm` if they exist. They belong to the newer database.
4. Start: `./krevon-server start`, or build and start with
   `docker compose up -d --build`.

If you start the older version without step 3, it does not start. The portal
shows **Krevon has not started** with the reason, `docker compose ps` shows
the container as unhealthy, `./krevon-server doctor` says so, and the log has
the same message. The database is not changed. The TVs treat the server as
stopped: they keep the database copy they have and show **Lost connection to
server** until it is back. Either do step 3, or install the newer version
again. With the newer version nothing is lost.

The Backups page also refuses to restore a snapshot that a newer Krevon made.

## Uninstalling

```sh
./krevon-server uninstall
```

This stops the server and removes its container and its image. It asks
first. Your media is never touched. Krevon's data (`confs/`, `logos/`,
`runtime/`) and `.env` stay, so installing again brings everything back.

To delete Krevon's data as well, add `--delete-data`. The script lists what
would be deleted and asks you to type the database folder's path. `--yes`
does not cover this. It refuses if the media folder is inside a data folder
or the other way round.

## By hand, with docker compose

The script runs ordinary Docker commands. This is the same install without
it, building from source.

1. Get the code.

   ```sh
   git clone https://github.com/rgeistlinger/krevon-tv krevon
   cd krevon
   ```

2. Create your `.env` file from the template.

   ```sh
   cp .env.example .env
   ```

3. Edit `.env`. Set `KREVON_MEDIA_DIR` to the absolute path of your media
   folder, and set `TZ` to your time zone.

   ```sh
   KREVON_MEDIA_DIR=/path/to/media
   TZ=Europe/Berlin
   ```

4. Build and start the container.

   ```sh
   docker compose up -d --build
   ```

   If `KREVON_MEDIA_DIR` is empty, Compose stops with
   `KREVON_MEDIA_DIR must be set in .env`.

5. Read the log to find the setup address.

   ```sh
   docker compose logs -f
   ```

   Look for these lines:

   ```
   [Krevon SETUP] Visit: http://192.168.1.50:7979/
   (any device on your LAN can complete setup)
   ```

6. Open that address in a browser and follow
   [First start and the setup wizard](#first-start-and-the-setup-wizard).

Useful commands, all run from the `krevon` folder:

| Command | What it does |
|---|---|
| `docker compose up -d` | Start in the background |
| `docker compose logs -f` | Follow the log |
| `docker compose down` | Stop |
| `docker compose restart` | Restart |
| `docker compose ps` | Show state and health |

To upgrade by hand: take a backup (**Server**, tab **Backups**), then
`git pull` and `docker compose up -d --build`, and follow the log until the
server is up. Nothing checks the result and nothing goes back for you; that
is what `./krevon-server update` adds.

To load a release's image by hand instead of building:
`docker load -i krevon-server-<version>-amd64.tar.gz`, then
`docker tag <the name it prints> krevon-krevon-master` and
`docker compose up -d --no-build`.

## `.env` variables

Compose reads `.env` from the folder that holds `docker-compose.yml`. The file
is ignored by git.

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `KREVON_MEDIA_DIR` | yes | none | Host path of your media folder. Mounted in the container at `/app/media`. |
| `TZ` | no | `UTC` | Time zone of the server process, as an IANA name such as `America/New_York`. Schedule times and log times use it. |
| `KREVON_CONFS_DIR` | no | `./confs` | Host folder for settings and station configs. Mounted at `/app/confs`. |
| `KREVON_LOGOS_DIR` | no | `./logos` | Host folder for logo images. Mounted at `/app/logos`. |
| `KREVON_RUNTIME_DIR` | no | `./runtime` | Host folder for the database, secrets, logs and backups. Mounted at `/app/runtime`. |
| `KREVON_TRANSCRIPTS` | no | `off` | Build option for speech-to-text transcripts: `off`, `cpu` or `gpu`. See below. |
| `KREVON_BUILD` | no | `unknown` | Build option. A label for this build, shown as `build` by `GET /version`. |
| `KREVON_UID`, `KREVON_GID` | no | `0` (root) | The user and group the server runs as inside the container. See [Running the container as your own user](#running-the-container-as-your-own-user). |
| `KREVON_NETWORK` | no | `host` | `bridge` for bridge networking. `./krevon-server` reads it to pick the Compose files; the server shows it on **Server > Features**. See [Host networking](#host-networking). |
| `KREVON_HOST` | no | empty | `synology` on a Synology NAS (the script writes it there), `nas` on another NAS. On a NAS without a hardware video encoder the server's first setup applies the light defaults. See [Synology-style NAS](#synology-style-nas). |
| `KREVON_PORT`, `KREVON_BIND` | no | `7979`, `0.0.0.0` | Bridge networking only: the port on the host and the host address to publish on. |
| `COMPOSE_PROJECT_NAME`, `KREVON_CONTAINER_NAME`, `KREVON_IMAGE` | no | `krevon`, `krevon-master`, `krevon-krevon-master` | Names of the Compose project, the container and the image. Only for [Two servers on one host](#two-servers-on-one-host). |

`TZ` matters. If it is wrong, every schedule runs at the wrong hour. Change it
with `./krevon-server install --timezone <zone>`, or in `.env` followed by
`./krevon-server restart` (`docker compose up -d`) to recreate the container.
`.env` is the only place the server's time zone is set; the setup wizard shows what
the server's clock says so that you can check it.

`KREVON_TRANSCRIPTS` and `KREVON_BUILD` are used when the image is **built**,
not when the container starts. After you change one, rebuild:
`docker compose up -d --build`.

- `KREVON_TRANSCRIPTS=off` (the default) leaves the transcription packages
  out of the image. Everything else works. The transcription task idles.
- `KREVON_TRANSCRIPTS=gpu` installs the transcription packages and the NVIDIA
  libraries they use. It adds several GB to the image. It needs an NVIDIA GPU
  and the GPU block described under
  [Optional: NVIDIA GPU](#optional-nvidia-gpu).
- `KREVON_TRANSCRIPTS=cpu` installs the transcription packages without the
  NVIDIA libraries. It works, but a whole library takes a very long time.
- Any other value stops the build with an error.

The image does not contain the `.git` folder, so the server cannot tell which
commit it was built from. `./krevon-server` records it for you. By hand, pass
`KREVON_BUILD` when you build:

```sh
KREVON_BUILD=$(git rev-parse --short HEAD) docker compose up -d --build
```

The server reads a few more environment variables. `docker-compose.yml` does
not pass them through, so setting them in `.env` alone has no effect. Add them
under `environment:` in `docker-compose.override.yml` instead:

| Variable | Meaning |
|---|---|
| `KREVON_VIDEO_ENCODER` | `h264_nvenc` to encode on an NVIDIA GPU. Default is `libx264` (CPU). |
| `KREVON_TMDB_API_KEY` | TMDB key. Overrides the key saved in the portal. |
| `KREVON_TVDB_API_KEY`, `KREVON_IMVDB_API_KEY`, `KREVON_DISCOGS_TOKEN` | Same, for those services. |
| `KREVON_OLLAMA_URL` | Address of an Ollama server. Default `http://127.0.0.1:11434`. |
| `KREVON_BREAK_JUDGE_MODEL` | Ollama model name for the break judge. |
| `KREVON_COOKIE_SECURE` | `1` forces the sign-in cookie to HTTPS only. `0` never does. Unset: decided per request. |
| `KREVON_CHAPTER_AUTO_DETECT` | `0` turns off automatic detection of commercial-break points after a library scan. To run it overnight only instead, use the **Chapter detection: any time** card on **Server > Features**, section **Background work**. |
| `KREVON_HEALTHCHECK_PORT` | Port the container's health check asks. Only needed if you start the server with its own `--port`; otherwise the check uses `server_port` from `main_config.json`. |

## Host networking

`docker-compose.yml` sets `network_mode: host`. The container shares the
host's network stack instead of getting its own.

**Why.** The master advertises itself on the LAN with mDNS (also called
Bonjour) as the service `_krevon._tcp`. Players use that to find the master
without you typing an address. mDNS is multicast traffic. With Docker's
default bridge network it stays inside the container and never reaches the
LAN.

**Side effects.**

- There is no port mapping. The server listens directly on the host, on the
  port in `main_config.json` (default 7979).
- Anything else on the host that uses that port conflicts with it.

**Bridge networking.** If you do not want the container on the host's
network, install with `./krevon-server install --network bridge`. The
container then gets its own network and one port is published
(`docker-compose.bridge.yml`; `KREVON_PORT` and `KREVON_BIND` in `.env`).
What you give up: the master cannot advertise itself, so on every player you
type the master's URL by hand. The **Browse** button in the player wizard
finds nothing. Do not change the HTTP port in the setup wizard on a bridge
install; change `KREVON_PORT` instead. By hand, Compose needs both files:
`docker compose -f docker-compose.yml -f docker-compose.bridge.yml up -d`, or
let the script build the command: `./krevon-server compose up -d`.

**Docker Desktop on macOS and Windows.** Host networking does not put the
container on your LAN there. `./krevon-server` refuses to run on a Mac, and on
Linux inside Windows (WSL) unless you insist. Bridge networking, as above, is
the only way to try, with these differences:

1. Open the wizard at the host's own LAN address. The address printed in the
   log is the container's internal address and will not work from another
   device.
2. On every player, type the master's URL by hand.

A Linux host is the supported way to run the master in Docker. On a Mac or
a Windows PC, use the Krevon Server app: see
[install-server-app.md](install-server-app.md).

**If you change the port.** With host networking the port is the server's own
setting. `./krevon-server install --port <n>` sets it before the first start.
Later, set it in the wizard (**This Server**, **Advanced**) or with
`server_port` in `main_config.json`, then restart.
The image's health check reads the same setting, so `docker compose ps` keeps
reporting the real state. Players that were set up with the old address need
the new one.

## Two servers on one host

One machine can run more than one Krevon server, for example a test server
beside the real one. Each needs its own folder, its own names and its own
port. `./krevon-server install` refuses to install over a server that belongs
to another folder; give the second one its names:

```sh
./krevon-server install --project krevon2 --container-name krevon2 \
    --image-name krevon2 --port 7980
```

That writes `COMPOSE_PROJECT_NAME`, `KREVON_CONTAINER_NAME` and `KREVON_IMAGE`
to this folder's `.env`. Every command of the script then acts on this
folder's server only. Give each server its own data folder too (the default,
the folder the script is in, does that). With host networking, both servers
advertise themselves on the LAN; give them different names in the wizard, or
use `--network bridge` for the second one.

## First start and the setup wizard

On the first start there is no configuration. The server runs in **setup
mode**: it only serves the setup wizard. The master's built-in channels are
created at the same time (see [first-channel.md](first-channel.md)).

Open the address the installer printed (it is also in the log, and
`./krevon-server status` shows it) on a device on the same LAN. Use the host's IP
address; `hostname -I` on the host shows it. Reserve that address for the
host in your router, so that it does not change. Setup is only accepted from a device on the home network that
connects directly, not through a tunnel or reverse proxy. If the page says the
address is not recognised, see [troubleshooting.md](troubleshooting.md).

The wizard has these steps. **Back** and **Next** move between them.

1. **Welcome.** Nothing to enter.
2. **Mode.** Pick **Server**.
3. **This Server.** A display name for the master (plain ASCII, up to 63
   characters). Players see this name when they search for a server. Under
   **Advanced** you can change the HTTP port (default 7979) and turn off
   **Advertise on local network (Bonjour)**.
4. **Admin Account.** Create the account you will sign in with.
   - Username: 2 to 32 letters, digits, dots, dashes or underscores.
   - Password: at least 8 characters, entered twice.

   This is the first administrator. It can add other users later. If an admin
   account already exists, the step says so and asks for nothing.
5. **Media Library.** The wizard lists the folders it found directly inside
   your media folder, with a count of media files in each. For each category,
   pick the folder that holds it, or leave it on **skip / add later**:

   | Category | Used for |
   |---|---|
   | TV Shows | Scheduled channels and the TV Shows channel |
   | Movies | The pay-per-view channel |
   | Commercials | Commercial breaks |
   | Bumps | Short clips between programmes |
   | Music | Music (channel 6) and music stations |
   | Music Videos | Music-video channels |
   | Games | ROMs for game rentals, one subfolder per console |
   | Adult | PIN-gated channels |

   Folder names do not have to match the category names. Anything you skip
   can be added later under **Library Admin**.

   If the wizard says **Media library not mounted**, `KREVON_MEDIA_DIR` is
   wrong. Run `./krevon-server install --media-dir <folder>` (or fix `.env`
   and run `docker compose up -d`) and reload the page.
6. **Server Clock.** Nothing to enter. The step shows the server's current
   time and time zone, and says whether they match the device you are using.
   Schedules run on the server's clock. If it is wrong, set `TZ` in `.env`
   (the step shows the line to use), run `docker compose up -d` and reload
   the page.
7. **TMDB API Key** (optional). Paste a key to get posters, episode titles
   and descriptions. Leave blank to skip. You can add it later in the portal
   under **Server**, tab **API Keys**.
8. **IGDB Credentials** (optional). A Client ID and Client Secret for game
   cover art. Enter both or neither. You can add them later under **Server**,
   tab **API Keys**.
9. **Adult PIN.** Only shown if you mapped an Adult folder. Exactly 4 digits.
   You can change it later under **Curation**, tab **Adult**.
10. **Review.** Check the summary, then click **Finish Setup**.

What happens next:

1. The server saves `confs/main_config.json`, creates the admin account and
   exits. Docker restarts the container. This usually takes under 10 seconds.
2. The page shows **Indexing your library…** with a running file count. Keep
   the page open until it finishes. A large library takes a while.
3. When it shows **Library indexed**, click **Open admin portal** and sign in
   with the admin account.

If you changed the HTTP port, the restarted server answers on the new port.
The page waits for it there, shows the new address and links to it. The
library is indexed in the background; **Library Admin** shows the progress.

Notes:

- The wizard refuses to run again once setup is complete.
- If `confs/main_config.json` already exists but cannot be parsed, the wizard
  shows **The configuration file can't be read** and will not save over it.
  See [troubleshooting.md](troubleshooting.md).
- When the wizard saves over an existing `main_config.json`, it keeps the
  previous file as `confs/main_config.json.before-setup`.
- A new server's dashboard shows a **Getting started** card with four steps:
  check your library, create a channel, build its schedule, connect a TV. The
  card goes away once you have a station of your own.
  [first-channel.md](first-channel.md) follows the same steps.
- A server that is set up but has no admin account shows a "create the first
  admin" form on the sign-in page instead. That form asks for a one-time
  **claim code** from the server log. See
  [troubleshooting.md](troubleshooting.md).
- There is no single settings page. What the wizard set lives in the portal
  under **Library Admin** (media folders), **Server** (tabs **Users**,
  **Features** and **API Keys**) and **Curation** (tab **Adult**). The
  server's name and port are `bonjour_name` and `server_port` in
  `main_config.json`.

## Running the container as your own user

The process in the container runs as the user in `KREVON_UID` and
`KREVON_GID` in `.env`. Unset means root.

- **As you** (what `./krevon-server install` chooses on a plain Linux host):
  the files Krevon writes to `confs/`, `logos/` and `runtime/` are yours. You
  can edit, copy and delete them without `sudo`, and Krevon can read exactly
  the media that you can read.
- **As root** (`--run-as root`; the default on a Synology-style NAS and when
  you are root yourself): Krevon can read any media folder, but its files on
  the host belong to root, and you need `sudo` to edit them.

To change it later, run the installer again with `--run-as user` or
`--run-as root`. The data folders must belong to the user the server runs as;
the installer refuses and prints the `chown` command if they do not:

```sh
sudo chown -R "$(id -u):$(id -g)" ./confs ./logos ./runtime
```

One case needs more: a media folder that your user can read only **through a
group**. A container gets the user and its main group, not the user's other
groups. The installer notices (the server sees no media) and says so. Either
run as root, or add the group in `docker-compose.override.yml`:

```yaml
services:
  krevon-master:
    group_add:
      - "<group id>"
```

By hand: set `KREVON_UID` and `KREVON_GID` in `.env` to the output of `id -u`
and `id -g`, make the three folders yours as above, and run
`docker compose up -d`. An override file with
`user: "${KREVON_UID}:${KREVON_GID}"`, as older instructions had it, still
works and is no longer needed.

Compose merges `docker-compose.override.yml` into the base file on every
`up`. The file is ignored by git.

**Read-only media.** The master writes into the media folder in a few cases:
album cover images next to music files, subtitle files next to videos,
imported commercials, and files you ask it to rename or convert. To forbid all
of that, mount the media read-only in the override file:

```yaml
services:
  krevon-master:
    volumes:
      - ${KREVON_MEDIA_DIR}:/app/media:ro
```

Features that need to write there will then fail or do nothing.

## Synology-style NAS

A NAS can be the master. The TVs play the files straight from the server,
so playback on the TVs is the same as with a bigger machine. What a NAS
does slowly is the work the server does besides that: re-encoding video
for a browser, and the background tasks that read whole video files.

### What to expect

- **Models.** Intel or AMD models, with 4 GB of RAM or more. Synology's
  ARM models (most "j" and many "play" models) have too little memory and
  no Container Manager, so they cannot run it. On DSM, **Control Panel >
  Info Center** names the processor.
- **Live TV in a browser: 1 channel at a time, at 960x540.** A browser
  playing a show or a movie counts towards the same limit.
- **No transcripts and no local LLM on the NAS itself.** Transcripts are
  off, and the release image does not include them. The break judge and
  the subtitle translator need an Ollama server, which a NAS is too slow
  to run. If another machine on your network runs Ollama, point both at
  it: set `KREVON_OLLAMA_URL`, for example `http://192.168.1.20:11434`,
  under `environment:` in `docker-compose.override.yml` (see
  [`.env` variables](#env-variables)), or `endpoint` in the `break_judge`
  and `subtitle_translate` blocks of `main_config.json`. Both work from
  transcripts, so they only have work for episodes that have one. Without
  an Ollama server they wait and do nothing.
- **Background tasks overnight.** Intro and credits detection, the
  episode check and chapter detection run only between 01:00 and 07:00
  (server time). Subtitle text from pictures (OCR) is off.

These are the **light defaults**. The server picks them by itself on its
first setup when it runs on a NAS, or on any machine with 4 cores or fewer
or less than 8 GB of RAM, and has no hardware video encoder. It sets only
what is not already set, and only once: an upgrade never changes them,
and a server that was set up before never gets them. `main_config.json`
records it under `profile`, with the reasons.

### Installing on DSM

On Synology DSM. Other NAS systems are similar.

1. **Check the processor.** **Control Panel > Info Center** names it. It
   must be Intel or AMD (see [What to expect](#what-to-expect)).
2. **Container Manager.** Install it from **Package Center**.
3. **SSH.** In **Control Panel > Terminal & SNMP**, tick **Enable SSH
   service**.
4. **A folder for Krevon.** In **Control Panel > Shared Folder**, create a
   shared folder named `docker` (Container Manager may have made it
   already). Krevon keeps its settings and database there.
5. **Sign in to the NAS** from a terminal on your computer (Mac: Terminal;
   Windows: PowerShell), with your DSM user name and the NAS's address:

   ```sh
   ssh your-user@nas-address
   ```

6. **Get the kit and install**, giving it your media folder. Here it is
   `/volume1/video`; File Station shows yours. `sudo` asks for your DSM
   password: on DSM only root may use Docker.

   ```sh
   cd /volume1/docker
   curl -LO https://downloads.krevon.tv/1.0.0/krevon-server-1.0.0-kit.tar.gz
   tar -xzf krevon-server-1.0.0-kit.tar.gz
   cd krevon
   sudo ./krevon-server install --media-dir /volume1/video
   ```

   The installer sets up the rest for a NAS by itself: it runs the server as
   root (DSM's shared folders grant access by group, which a container
   running as another user does not get) and writes `KREVON_HOST=synology`
   into `.env`, which tells the server it runs on a NAS. Host networking
   works on DSM, so the TVs find the server by themselves.
7. **The address.** The installer prints it. It is also under **Control
   Panel > Network > Network Interface**. Open it and continue with
   [First start and the setup wizard](#first-start-and-the-setup-wizard).

Afterwards, run every `./krevon-server` command in `/volume1/docker/krevon`
with `sudo`, for example `sudo ./krevon-server status`.

The script was tested on DSM 7.4 (an Intel model with 8 GB of RAM):
install, first setup, update and rollback. Install the release rather than
building from source: building on a NAS took 13 to 26 minutes.

### Advanced: by hand, and running as your NAS user

You do not need any of this for the steps above.

- **`.env` by hand.** If you write `.env` yourself instead of letting the
  installer write it, add `KREVON_HOST=synology` to it. To keep `confs`,
  `logos` and `runtime` in a folder of your own, use absolute paths:

  ```sh
  KREVON_MEDIA_DIR=/volume1/video
  KREVON_CONFS_DIR=/volume1/docker/krevon-data/confs
  KREVON_LOGOS_DIR=/volume1/docker/krevon-data/logos
  KREVON_RUNTIME_DIR=/volume1/docker/krevon-data/runtime
  TZ=Europe/Berlin
  ```

  Create those folders before the first start. Then run
  `sudo ./krevon-server install` in the kit's folder: it reads the `.env`
  you wrote and shows any line it would change before it changes it.

- **Running as your NAS user** instead of root, so that File Station can
  edit Krevon's files: set `KREVON_UID` and `KREVON_GID` in `.env` (`id`
  on the NAS prints yours) and add the group that grants access to the
  shared folders in `docker-compose.override.yml`, next to
  `docker-compose.yml`:

  ```yaml
  services:
    krevon-master:
      group_add:
        - "101"
  ```

  `101` is the group ID of `administrators` on DSM. On a plain Linux host
  you do not need `group_add`.

- **The wizard shows an empty media folder.** Check what the container
  sees:

  ```sh
  cd /volume1/docker/krevon
  sudo ./krevon-server compose exec krevon-master id
  sudo ./krevon-server compose exec krevon-master ls /app/media
  ```

  With `group_add`, the `id` output must list that group. If it does not,
  the override file is not being read: it must sit next to
  `docker-compose.yml`.

- **File modes.** If your shell's umask makes new files private (for
  example `077`), files you unpack may not be readable by other users. The
  server still runs; other tools on the NAS may not read the folder.

### Undoing the light defaults

Open **Server > Features**, section **Background work**. A card the light
defaults switched off or limited says so in one line, for example "Off by
default on this server: no hardware encoder, Synology NAS". Switch the card
on to run that work the standard way: Live TV at 2 channels and 1280x720,
OCR on, the other tasks at any time. Transcripts are on the **Whisper
Transcription** card under **Local LLM**; switching them on only helps in an
image built with `KREVON_TRANSCRIPTS=cpu`. The top of the section shows
what the server found: cores, RAM, hardware encoder, NAS and network.

Each switch takes effect without a restart. Live TV can also be tuned on
**Stream Settings**. A card you have switched no longer mentions the light
defaults, whichever way you set it.

## Optional: NVIDIA GPU

A GPU is optional. With one, the master can:

- encode video for browser playback and file conversion with NVENC (the
  NVIDIA hardware encoder), and
- run speech-to-text transcripts much faster.

`docker-compose.override.yml.example` has an **NVIDIA GPU** block for this.

1. Install the NVIDIA driver and the NVIDIA Container Toolkit on the Docker
   host. Follow NVIDIA's instructions for your distribution.

2. Create `docker-compose.override.yml` if you have none
   (`cp docker-compose.override.yml.example docker-compose.override.yml`).
   Activate the NVIDIA GPU block by removing the leading `#` from its lines.
   The result is:

   ```yaml
   services:
     krevon-master:
       deploy:
         resources:
           reservations:
             devices:
               - driver: nvidia
                 count: all
                 capabilities: [gpu]
       environment:
         - KREVON_VIDEO_ENCODER=h264_nvenc
         - NVIDIA_DRIVER_CAPABILITIES=all
   ```

   `KREVON_VIDEO_ENCODER` is the Krevon setting. The device reservation and
   `NVIDIA_DRIVER_CAPABILITIES` are Docker and NVIDIA Container Toolkit
   settings. If you already have a `services: krevon-master:` block in the
   file, merge the keys into it.

3. For transcripts on the GPU, also set `KREVON_TRANSCRIPTS=gpu` in `.env`.

4. Rebuild and recreate the container.

   ```sh
   docker compose up -d --build
   ```

5. Check that the encoder is there.

   ```sh
   docker compose exec krevon-master ffmpeg -hide_banner -encoders | grep nvenc
   ```

How Krevon behaves:

- `KREVON_VIDEO_ENCODER` accepts `libx264` (default) and `h264_nvenc`. Any
  other value falls back to `libx264`.
- If `h264_nvenc` is requested but the container's ffmpeg does not list it,
  Krevon logs that and uses `libx264`. Nothing breaks.
- In an image built with transcripts, transcription tries the GPU first on
  every run and falls back to the CPU if the GPU cannot be used.
- The **Convert** tool under **Library Admin** preselects the GPU encoder
  only when the server reports a working one. Otherwise it preselects the CPU
  encoder.
- The setting is an environment variable on purpose. It is not synced to
  players.
- Without the GPU block the server encodes on the CPU. That is fine for a few
  streams.

See [optional-services.md](optional-services.md) for transcripts and the
local LLM.

## Backups and restore

### What the built-in backup covers

The built-in backup is a snapshot of the database,
`runtime/krevon_fluid.db`. The database holds the library index, schedules,
lineup rules, watch progress and the credit ledgers.

It does **not** cover:

- `runtime/secrets.json` (API keys, PINs, the media-library key)
- `runtime/users.json` (accounts)
- `runtime/paired_players.json` (approved TVs)
- `confs/` (settings and station configs)
- your media

### Automatic and manual snapshots

- A snapshot is taken every day at 03:00 server time. Change the hour with
  `backup_auto_hour` in `main_config.json`. A negative value turns daily
  snapshots off.
- A snapshot is also taken:
  - before an automatic schedule extension (label `preAutoExtend_<station>`);
  - before **Generate Schedule** and **Wipe Schedule** on the **Schedule**
    tab **Grid (legacy)** (labels `preAddTime_<station>` and
    `preScheduleRebuild_<station>`);
  - before the first start of a new version (label `preUpgrade`). "New
    version" means the version number changed, or the database schema
    version did;
  - before a restore (label `preRestore`, pinned);
  - by `./krevon-server update`, before it changes anything (label
    `preUpdate`).
- **Rebuild schedule** and **Rebuild all stations** on the **Lineup** tab do
  **not** take a snapshot. Take one by hand first if you want a way back to
  the schedule as it was.
- To take one yourself: portal, **Server**, tab **Backups**, or
  `./krevon-server backup` on the host. Both use the same safe method; never
  copy `krevon_fluid.db` by hand while the server runs.
- Snapshots are files in `runtime/backups/`, named
  `krevon_fluid_<date>_<time>[_<label>].db`.
- Old snapshots are deleted automatically. Each kind (daily, pre-rebuild,
  manual and so on) keeps its newest 5. **Pin** a snapshot on the Backups page
  to keep it for good. (`backup_retention_count` changes the number, but in
  this release only for the clean-up that runs when you create a snapshot by
  hand. Automatic snapshots always clean up to 5.)

### Restore a snapshot

1. Open **Server**, tab **Backups**.
2. Click **Restore** next to the snapshot.
3. Enter the password of the account you are signed in with. This confirms
   the restore. Wrong attempts are rate-limited like sign-in.
4. The master restores in place and reloads. Before it does, it takes a
   pinned snapshot of the current database, so you can go back.

A schedule rebuild that is running during a restore may fail. Start it again
afterwards.

### Back up the whole install

To be able to rebuild the master on a new machine, copy the state folders:

1. Stop the server: `./krevon-server stop` (or `docker compose down`).
2. Copy the folders behind `KREVON_CONFS_DIR`, `KREVON_RUNTIME_DIR` and
   `KREVON_LOGOS_DIR`, and your `.env` and `docker-compose.override.yml`.
3. Start it: `./krevon-server start` (or `docker compose up -d`).

`runtime/` contains secrets in plain text. Protect the copy.

To restore on a new machine, install as above, put the copied folders in
place before the first start, and start the container.

## Where data lives

| Host folder | In the container | Contents |
|---|---|---|
| `confs/` | `/app/confs` | `main_config.json` (server settings), one JSON file per station, guide settings, and `main_config.json.before-setup` if the wizard saved over an existing file |
| `runtime/` | `/app/runtime` | See below |
| `logos/` | `/app/logos` | Logo images |
| your media folder | `/app/media` | Your library |

Inside `runtime/`:

| Path | Contents |
|---|---|
| `krevon_fluid.db` | The database |
| `backups/` | Database snapshots |
| `secrets.json` | API keys, PINs, the media-library key. Mode 0600, not encrypted. |
| `users.json`, `sessions.json` | Accounts (password hashes) and sign-in sessions |
| `paired_players.json` | Approved TVs (token hashes only) |
| `trusted_hosts.json` | Host names the server learned to trust |
| `auto_extend_config.json` | Auto-extend settings |
| `krevon.log` | Server log |
| `last_version.json` | The version that last ran, used to decide when to take a `preUpgrade` snapshot |
| `newer-database-<date>_<time>/` | Only after an update was undone: the database the newer version had started to use, kept instead of deleted. Safe to delete once you are sure you will not go forward to that version with it. |
| `transcripts/`, `whisper-models/` | Transcripts and the downloaded speech models (only with a transcripts build) |
| `music_art/`, `channel_logos/`, caches | Generated and uploaded images |
| `hls/` | Temporary browser-stream segments |
| `guide_images/` | Your own pictures for the Guide channel (none ship) |
| `standby.png`, `brb.png`, `*.mp4`, `guide_audio/` | Shipped defaults |

Beside the script, not in a data folder: `.env` (this install's settings) and
`.krevon-server/` (the script's notes: logs of installs and updates, downloads
in progress, copies of `.env` from before it was changed, and which release
is installed).

Paths you type into the portal are paths **inside the container**. Your
library is under `/app/media/...` there, whatever it is called on the host.

Next: [install-player.md](install-player.md).
