#!/usr/bin/env python3
"""Take a freshly installed Krevon server through its first hour, over
HTTP, the way a person does it in the browser.

    python3 tests/installer/first_run.py --url http://127.0.0.1:7979 \
        --media-dir /path/to/the/media/folder/on/this/machine

What it does, in the order docs/install-master.md and
docs/first-channel.md describe:

  1. the setup wizard: reads /system/setup/status and the folders the
     server found, then saves — server mode, an admin account, the media
     folders mapped by name — exactly the request static/setup.js sends;
  2. waits for the server to restart into normal mode and for the first
     library scan to finish;
  3. signs in;
  4. creates a Standard station from the template (Stations, + New
     Station);
  5. adds a Lineup rule for the first show in the library and presses
     Rebuild schedule;
  6. asks what is on that channel right now and checks that it is a
     file that exists in the media folder.

It fails loudly, with the server's own answer, at the first step that
does not go as the documentation says. Standard library only, so it runs
anywhere Python 3 does — in CI (.github/workflows/install.yml), from
tools/release-server.sh, or by hand against any fresh install.

The admin password is made up here for this one throw-away server and is
never printed. Give --password-file to use (and keep) one of your own.
"""
from __future__ import annotations

import argparse
import datetime as dt
import http.cookiejar
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

USERNAME = "firstrun"
STATION = "KTST"
CHANNEL = 20
# setup.js's KNOWN_CATEGORIES: a folder of this name is mapped to the
# category of the same name, like the wizard's own pre-selection.
CATEGORIES = ("shows", "movies", "commercials", "bumps", "music", "games")


class Failed(Exception):
    pass


class Server:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))

    def call(self, method: str, path: str, body=None, timeout: float = 60.0):
        """(status, parsed body). Status 0 = nothing answered."""
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data,
                                         headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except (urllib.error.URLError, OSError):
            return 0, None
        try:
            return status, json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return status, raw.decode("utf-8", "replace")[:500]

    def need(self, method: str, path: str, body=None, expect=(200, 201), timeout: float = 60.0):
        status, parsed = self.call(method, path, body, timeout)
        if status not in expect:
            raise Failed("%s %s answered %s: %s" % (method, path, status or "nothing",
                                                    json.dumps(parsed)[:600]))
        return parsed


def step(text: str) -> None:
    print("  [..] " + text, flush=True)


def done(text: str) -> None:
    print("  [ok] " + text, flush=True)


def wait_for(what: str, check, seconds: float, every: float = 1.0):
    deadline = time.time() + seconds
    last = None
    while time.time() < deadline:
        last = check()
        if last:
            return last
        time.sleep(every)
    raise Failed("gave up waiting %d s for %s" % (seconds, what))


def setup_wizard(server: Server, password: str) -> None:
    status = server.need("GET", "/system/setup/status")
    if not status.get("setup_required"):
        # A second run against the same server (with --password-file)
        # carries on after the wizard.
        done("the server is already set up; skipping the wizard")
        return
    if status.get("config_error"):
        raise Failed("the server reports a broken config: %s" % status["config_error"])
    scan = server.need("GET", "/system/setup/scan_media_root")
    folders = {}
    for entry in scan.get("subdirs") or scan.get("directories") or []:
        if isinstance(entry, dict) and entry.get("name"):
            folders[entry["name"].lower()] = entry
    if not folders:
        raise Failed("the wizard found no folders in the media folder: %s" % json.dumps(scan)[:400])
    roots = {name: folders[name]["path"] for name in CATEGORIES if name in folders}
    if "shows" not in roots:
        raise Failed("the media folder has no 'shows' folder; found: %s" % sorted(folders))
    done("the wizard sees the media folder: " + ", ".join(
        "%s (%s files)" % (name, folders[name].get("files", "?")) for name in sorted(roots)))

    payload = {
        "mode": "master",
        "bonjourName": "Krevon first run",
        # A throw-away server has no business announcing itself to the
        # home network's TVs.
        "bonjourEnabled": False,
        "serverPort": int(status.get("server_port") or 7979),
        "libraryRoots": roots,
        "adminUsername": USERNAME,
        "adminPassword": password,
    }
    setup_process = started_at(server)
    saved = server.need("POST", "/system/setup/save", payload)
    if not saved.get("ok"):
        raise Failed("setup was not saved: %s" % saved)
    done("setup saved; the server restarts into normal mode")

    # The setup-mode process writes the config and exits half a second
    # later; in between it already answers "setup done". Signing in then
    # hit the restart and got no answer (first Synology install,
    # 2026-11-29). So wait for a server that started after the save.
    def restarted():
        now = started_at(server)
        if not now or now == setup_process:
            return False
        status, body = server.call("GET", "/system/setup/status", timeout=5)
        return status == 200 and isinstance(body, dict) and not body.get("setup_required")
    # setup.js gives the restart 60 s; so does this.
    wait_for("the server to come back after setup", restarted, 60)
    done("the server is back, in normal mode")


def started_at(server: Server):
    """When the answering server process started (None: no answer)."""
    status, body = server.call("GET", "/system/health", timeout=5)
    if status != 200 or not isinstance(body, dict):
        return None
    return (body.get("uptime") or {}).get("api_server_started_at")


def sign_in(server: Server, password: str) -> None:
    answer = server.need("POST", "/auth/login", {"username": USERNAME, "password": password})
    if not answer.get("ok"):
        raise Failed("sign-in refused: %s" % answer)
    me = server.need("GET", "/auth/me")
    done("signed in as %s (%s)" % (USERNAME, (me.get("user") or me).get("role", "?")))


def wait_for_library(server: Server) -> str:
    """Wait for the first scan, return the tag of the first show."""
    def shows():
        # Ready = no scan running any more and the shows are listed. (On
        # a server that was scanned long ago the scan status says
        # nothing at all; the shows being there is what counts.)
        status, body = server.call("GET", "/library/rebuild/status", timeout=10)
        if status == 200 and isinstance(body, dict):
            if body.get("state") == "error":
                raise Failed("the library scan failed: %s" % body)
            if body.get("state") == "running":
                return None
        status, body = server.call("GET", "/library/tv-shows", timeout=30)
        rows = body.get("shows") if isinstance(body, dict) else body
        return rows if status == 200 and rows else None
    rows = wait_for("the library scan to list a show", shows, 300, every=2)
    first = rows[0]
    tag = first.get("derived_tag") or first.get("tag") or first.get("name")
    done("library scanned: %d show(s); first is %r" % (len(rows), first.get("show_title") or tag))
    return tag


def station_names(server: Server):
    listing = server.need("GET", "/stations")
    return [(row.get("station_conf") or {}).get("network_name")
            for row in listing.get("stations") or []]


def create_station(server: Server) -> None:
    if STATION in station_names(server):
        done("station %s is already there" % STATION)
        return
    template = server.need("GET", "/stations/template/standard")
    conf = template["station_conf"]
    conf["network_name"] = STATION
    conf["channel_number"] = CHANNEL
    server.need("POST", "/stations", {"station_conf": conf})
    names = station_names(server)
    if STATION not in names:
        raise Failed("the new station is not in the station list: %s" % names)
    done("station %s created on channel %d from the Standard template" % (STATION, CHANNEL))


def program_and_rebuild(server: Server, show_tag: str) -> None:
    rule = {
        "station_name": STATION,
        "source_type": "show",
        "source_ref": show_tag,
        "days": ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"],
        # A day-part that covers the whole day, so that whenever this
        # runs, the show is what is on.
        "kind": "fill",
        "start_time": "00:00",
        "end_time": "24:00",
        "duration_minutes": 30,
        "order_mode": "sequential",
    }
    existing = server.need("GET", "/programming/rules?station=" + urllib.parse.quote(STATION))
    if existing.get("rules"):
        done("the station already has a lineup rule")
    else:
        server.need("POST", "/programming/rules", rule)
        done("lineup rule added: %r, every day, all day, in order" % show_tag)
    started = server.need("POST", "/programming/rules/rebuild?station=" + urllib.parse.quote(STATION))
    task = started.get("task_id")
    if not task:
        raise Failed("Rebuild schedule gave no task: %s" % started)

    def rebuilt():
        status, body = server.call("GET", "/programming/overrides/regen-status?task_id=" + task, timeout=30)
        if status != 200 or not isinstance(body, dict):
            return None
        if body.get("state") == "error":
            raise Failed("the rebuild failed: %s" % body.get("error"))
        return body if body.get("state") == "done" else None
    wait_for("the schedule rebuild", rebuilt, 600, every=2)
    done("schedule rebuilt")


def on_now(server: Server, media_dir: str) -> None:
    now = dt.datetime.now().replace(microsecond=0)
    # The server's clock and this machine's may be in different zones;
    # ask for a generous window and take the server's own "now" answer.
    tonight = server.need("GET", "/programming/rules/tonight?station=%s&hours=2" % urllib.parse.quote(STATION))
    blocks = tonight.get("blocks") or []
    if not blocks:
        raise Failed("the station has no schedule around now: %s" % json.dumps(tonight)[:400])
    server_now = dt.datetime.fromisoformat(tonight["now"])
    span = "start=%s&end=%s" % (urllib.parse.quote(server_now.isoformat()),
                                urllib.parse.quote((server_now + dt.timedelta(minutes=1)).isoformat()))
    schedule = server.need("GET", "/schedules/%s?%s" % (urllib.parse.quote(STATION), span))
    paths = []

    def collect(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("path", "realpath", "file_path") and isinstance(value, str):
                    paths.append(value)
                else:
                    collect(value)
        elif isinstance(node, list):
            for item in node:
                collect(item)
    collect(schedule.get("schedule_blocks"))

    # Docker names a file by its path in the container (/app/media/...);
    # the Mac and Windows server apps by its path under the data folder
    # (media/...), 2026-12-03.
    def under_media(p):
        if p.startswith("media/"):
            return p[len("media/"):]
        if "/media/" in p:
            return p.split("/media/", 1)[1]
        return None
    media = [(p, under_media(p)) for p in paths if under_media(p)]
    if not media:
        raise Failed("what is on now names no media file: %s" % json.dumps(schedule)[:800])
    inside, relative = media[0]
    on_disk = os.path.join(media_dir, relative)
    if not os.path.isfile(on_disk):
        raise Failed("on now: %s — but %s does not exist on this machine" % (inside, on_disk))
    done("on %s right now (%s): %r — a real file: %s" % (
        STATION, tonight["now"][11:16], blocks[0].get("title"), relative))
    del now


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", required=True, help="the server's address, e.g. http://127.0.0.1:7979")
    parser.add_argument("--media-dir", required=True,
                        help="the media folder on THIS machine (the one mounted at /app/media)")
    parser.add_argument("--password-file",
                        help="file holding the admin password to use; made (mode 600) when missing")
    args = parser.parse_args(argv)

    password = secrets.token_urlsafe(18)
    if args.password_file:
        if os.path.isfile(args.password_file):
            with open(args.password_file, encoding="utf-8") as f:
                password = f.read().strip()
        else:
            fd = os.open(args.password_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(password + "\n")

    server = Server(args.url)
    print("First run against %s" % server.base, flush=True)
    try:
        if server.call("GET", "/system/health", timeout=10)[0] != 200:
            raise Failed("nothing healthy answers at %s" % server.base)
        setup_wizard(server, password)
        sign_in(server, password)
        tag = wait_for_library(server)
        create_station(server)
        program_and_rebuild(server, tag)
        on_now(server, os.path.abspath(args.media_dir))
    except Failed as e:
        print("  [XX] " + str(e), file=sys.stderr, flush=True)
        return 1
    print("First run complete.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
