# Krevon Headless Master Server
#
# Runs the FastAPI admin server without any display/player dependencies.
# Designed for deployment on a NAS (Synology, etc.) via Docker.
#
# Build:  docker build -t krevon-master .
# Run:    docker-compose up -d
#
# Volume mounts map NAS directories into the container so station
# configs, catalog content, and the runtime database persist outside
# the container lifecycle.

# Pinned to the exact image the master runs (python:3.12-slim as of
# 2026-05-19, Python 3.12.13, Debian 13): a `--pull` or a build on
# another box (the NAS lifeboat) gets the same base, not whatever the
# tag points at that day. Bump on purpose, like constraints-headless.txt.
FROM python:3.12-slim@sha256:090ba77e2958f6af52a5341f788b50b032dd4ca28377d2893dcf1ecbdfdfe203

# Install mpv + ffmpeg for the master-side Live TV broadcaster
# (livetv_broadcaster.py, v4 architecture):
#   * mpv subprocess: decodes the schedule, normalizes timestamps
#     via fps=N + aresample=async=1 filters, encodes once to
#     mpegts on stdout. Handles file-boundary transitions seamlessly
#     — same battle-tested code path the bedroom + Mac mini players
#     have run reliably for years.
#   * ffmpeg subprocess: `-re -c copy -f hls`. Reads mpv's output
#     at native frame rate (the canonical real-time clock for live
#     fake-streaming), remuxes packets into HLS segments without
#     re-encoding. `-c copy` keeps the pipe drained so transient
#     stalls can't back-pressure mpv (the v2 failure mode).
# `libmpv2` was kept from the v3 attempt; harmless to leave (small
# package, used by `mpv` binary at runtime via dlopen).
# libmpv2 ships the libmpv.so.2 that python-mpv loads via ctypes —
# the apt `mpv` binary alone does NOT expose the shared lib. On
# Debian 13 (trixie/slim) libmpv2 is a separate package; without it
# the broadcaster fails fast with "Cannot find libmpv in the usual
# places" the moment the first viewer hits /livetv/channel/N/...
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg mpv libmpv2 \
    # WeasyPrint runtime deps for the printable Guide (PDF export).
    # v62+ no longer needs GObject Introspection; only pango + its
    # ft2 binding + their shared deps (cairo, harfbuzz, fontconfig
    # come in transitively). Without these, /export/tvguide?format=pdf
    # 500s with "no library called 'pango-1.0-0' was found".
    # libharfbuzz-subset0 (release review 2026-11-28): WeasyPrint embeds
    # only the glyphs a PDF uses, with HarfBuzz's subsetter when it finds
    # libharfbuzz-subset.so.0 and with fontTools otherwise — and it warns
    # once per font, on every PDF, that the fontTools way is going away.
    libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
    # Phase D.2 — PGS subtitle OCR. tesseract-ocr is the OCR engine;
    # tesseract-ocr-eng is the English language data (~30 MB).
    # mkvtoolnix provides mkvextract, which pgsrip uses to pull PGS
    # tracks out of .mkv containers. libmagic1 is a pgsrip dependency
    # (file-type sniffing). Together ~150 MB to the image; acceptable
    # tradeoff for offline-first subtitle generation on Blu-ray rips.
    tesseract-ocr tesseract-ocr-eng mkvtoolnix libmagic1 \
    # The old zone names (US/Eastern, US/Pacific, ...) live in their own
    # package since Debian 13. A Synology reports its zone that way and
    # the installer writes it to .env as TZ; without this package the
    # server quietly ran on UTC (first DSM install, 2026-11-29).
    tzdata-legacy \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies (headless subset — no mpv, no PySide6),
# held to the exact versions in constraints-headless.txt: a rebuild
# never upgrades anything on its own (pgsrip 0.3.0, 2026-10-04).
COPY install/requirements-headless.txt install/constraints-headless.txt ./
RUN pip install --no-cache-dir -r requirements-headless.txt -c constraints-headless.txt

# Whisper transcripts are opt-in at build time (they add several GB and,
# without a GPU, would grind through the whole library on the CPU):
#   KREVON_TRANSCRIPTS=off  (default) — not installed; the agent idles
#   KREVON_TRANSCRIPTS=cpu            — faster-whisper only
#   KREVON_TRANSCRIPTS=gpu            — faster-whisper + NVIDIA libraries
# Set it in .env; docker-compose.yml passes it through.
ARG KREVON_TRANSCRIPTS=off
COPY install/requirements-transcripts.txt install/requirements-transcripts-gpu.txt ./
RUN case "$KREVON_TRANSCRIPTS" in \
      gpu) pip install --no-cache-dir -r requirements-transcripts.txt \
               -r requirements-transcripts-gpu.txt -c constraints-headless.txt ;; \
      cpu) pip install --no-cache-dir -r requirements-transcripts.txt \
               -c constraints-headless.txt ;; \
      off) echo "Whisper transcripts not installed (KREVON_TRANSCRIPTS=off)" ;; \
      *)   echo "KREVON_TRANSCRIPTS must be off, cpu or gpu (got '$KREVON_TRANSCRIPTS')" >&2; exit 1 ;; \
    esac

# Copy application code
COPY . .

# Every Python process in the image runs install/sitecustomize.py first
# (numpy on an ARM VM of an Apple Silicon Mac; see that file).
RUN cp install/sitecustomize.py "$(python3 -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')/sitecustomize.py"

# Which commit this image was built from, for GET /version and bug
# reports (the image has no .git). Optional: build with
#   KREVON_BUILD=$(git rev-parse --short HEAD) docker compose up -d --build
# Placed after COPY so changing it never invalidates the pip layers.
ARG KREVON_BUILD=unknown
ENV KREVON_BUILD=${KREVON_BUILD}

# Belt-and-suspenders for the 2026-05-17 prod incident: the NAS
# shell umask is 077, so `git pull` on the host can write source
# files as 0600. COPY preserves host modes. The container runs as
# root, which reads such files anyway — but an install that sets
# `user:` in its compose override does not: unreadable source → boot
# import crash-loop.
# The real fix is `umask 022` in the build user's ~/.profile, but that only
# applies to login shells; this makes the image readable regardless
# of how the files arrived on the host. Dirs +rx, files +r.
RUN chmod -R a+rX /app

# Stash a copy of the git-tracked runtime/ defaults at a sibling
# path. /app/runtime is bind-mounted at runtime (compose.yml maps
# the operator's persistent runtime/ folder onto it for the DB,
# logs, music_art cache, etc.), which means anything we put into
# /app/runtime in the image is invisible at runtime. The entrypoint
# overlays /app/runtime-defaults/* onto /app/runtime/* on every
# container start, so a new commit that updates standby.png /
# brb.png / signoff.mp4 / off_air_pattern.mp4 / etc. ALWAYS makes
# it onto every test + prod master after `docker compose up -d
# --build`. See docker-entrypoint.sh's overlay step.
RUN cp -a runtime /app/runtime-defaults

# Default port (can be overridden via main_config.json or --port flag)
EXPOSE 7979

# Health check — hit the system health endpoint via Python (we don't
# install curl in the slim image to keep it small). urllib raises on
# any non-2xx so a failed health response surfaces as exit 1.
# Health-check timeout bumped to 30s (from 5s) because the
# subtitle_ocr_agent runs Tesseract subprocesses that, on a busy
# NAS, can starve the FastAPI event loop briefly. The /system/health
# endpoint is trivial under normal load, but a 5s ceiling produced
# spurious unhealthy flips during PGS rips. 30s is comfortable —
# the check still catches real crashes (where the response never
# comes) without confusing CPU pressure for failure.
# The script asks the port the server listens on (server_port in
# main_config.json): with the port fixed at 7979 here, a server moved
# to another port stayed "unhealthy" for good.
HEALTHCHECK --interval=30s --timeout=30s --start-period=10s \
    CMD python3 /app/docker-healthcheck.py || exit 1

RUN chmod +x docker-entrypoint.sh
CMD ["./docker-entrypoint.sh"]
