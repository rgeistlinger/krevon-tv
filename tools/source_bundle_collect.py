"""Collect the source of what is inside a Krevon server image.

Run INSIDE a throw-away container made from that image, by
tools/source-bundle.sh (which pipes this file to the container's
Python). It writes into the folder given as its first argument:

  python/      the source distribution of every installed Python package,
               at the installed version, from the Python package index —
               checked against the index's SHA-256
  python/NOT-SOURCE/  for a package that publishes no source distribution:
               the wheel that is installed, kept so that the exact thing
               shipped is on file (a pure-Python wheel IS its source)
  cpython/     the source of the Python interpreter the image runs
  debian/      (second mode, "debian-snapshot") source packages the live
               Debian archive no longer has, from snapshot.debian.org
  python-components.tsv, embedded-native.tsv, python-missing.tsv

Nothing is built and nothing is installed: files are downloaded and
their checksums compared. Standard library only.
"""
from __future__ import annotations

import hashlib
import importlib.metadata as metadata
import json
import os
import platform
import sys
import time
import urllib.error
import urllib.request

AGENT = {"User-Agent": "krevon-source-bundle (stdlib urllib)"}


TRIES = 4


def _again(attempt: int, error: Exception) -> bool:
    """Whether to try once more: yes for anything that looks like the
    network or a busy server (snapshot.debian.org times out now and
    then), no for "there is no such file"."""
    if isinstance(error, urllib.error.HTTPError) and error.code in (403, 404, 410):
        return False
    if attempt >= TRIES:
        return False
    time.sleep(5 * attempt)
    return True


def fetch(url: str, timeout: float = 120.0) -> bytes:
    attempt = 0
    while True:
        attempt += 1
        try:
            request = urllib.request.Request(url, headers=AGENT)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except (urllib.error.URLError, OSError) as e:
            if not _again(attempt, e):
                raise


def download(url: str, dest: str, sha256: str = "", sha1: str = "") -> None:
    """Fetch to dest (skipped when a file with the right checksum is
    already there, so a second run only fetches what is missing)."""
    def digest_ok(path):
        if not (sha256 or sha1):
            return os.path.getsize(path) > 0
        h = hashlib.sha256() if sha256 else hashlib.sha1()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        return h.hexdigest() == (sha256 or sha1)
    if os.path.isfile(dest) and digest_ok(dest):
        return
    tmp = dest + ".part"
    attempt = 0
    while True:
        attempt += 1
        try:
            request = urllib.request.Request(url, headers=AGENT)
            with urllib.request.urlopen(request, timeout=300) as response, open(tmp, "wb") as out:
                for block in iter(lambda: response.read(1 << 20), b""):
                    out.write(block)
            break
        except (urllib.error.URLError, OSError) as e:
            if not _again(attempt, e):
                raise
    if not digest_ok(tmp):
        os.remove(tmp)
        raise RuntimeError("checksum of %s does not match" % url)
    os.replace(tmp, dest)


def licence_of(dist) -> str:
    meta = dist.metadata
    value = (meta.get("License-Expression") or "").strip()
    if not value:
        value = (meta.get("License") or "").strip().splitlines()[0:1]
        value = value[0] if value else ""
    if not value or len(value) > 80:
        named = [c.split("::")[-1].strip() for c in meta.get_all("Classifier") or []
                 if c.startswith("License ::")]
        value = "; ".join(named) or value[:80]
    return value or "see the package's licence files"


def embedded(dist):
    """Ready-built libraries and programs a wheel carries inside it:
    files in a *.libs folder (put there by auditwheel) and programs in a
    binaries/ folder."""
    found = []
    for item in dist.files or []:
        text = str(item)
        base = os.path.basename(text)
        if ".libs/" in text and (".so" in base):
            found.append(base)
        elif "/binaries/" in text and not base.endswith((".py", ".pyc", ".md", ".txt")):
            found.append(base)
    return sorted(found)


def collect_python(out: str) -> int:
    folder = os.path.join(out, "python")
    not_source = os.path.join(folder, "NOT-SOURCE")
    os.makedirs(not_source, exist_ok=True)
    components, natives, missing = [], [], []
    dists = sorted(metadata.distributions(), key=lambda d: (d.metadata["Name"] or "").lower())
    for dist in dists:
        name, version = dist.metadata["Name"], dist.version
        if not name:
            continue
        files = []
        note = ""
        try:
            info = json.loads(fetch("https://pypi.org/pypi/%s/%s/json" % (name, version)))
            releases = info.get("urls") or []
        except (urllib.error.URLError, ValueError, OSError) as e:
            releases = []
            note = "the package index did not answer for this version: %s" % e
        sdists = [u for u in releases if u.get("packagetype") == "sdist"]
        if sdists:
            chosen = sdists[0]
            dest = os.path.join(folder, chosen["filename"])
            try:
                download(chosen["url"], dest, sha256=chosen["digests"]["sha256"])
                files.append("python/" + chosen["filename"])
            except Exception as e:  # noqa: BLE001 — recorded, the run goes on
                note = "source distribution could not be fetched: %s" % e
        elif releases:
            # No source distribution published. Keep a wheel: the
            # universal one if there is one, else the first.
            wheels = [u for u in releases if u.get("packagetype") == "bdist_wheel"]
            pure = [u for u in wheels if u["filename"].endswith("-none-any.whl")]
            chosen = (pure or wheels or [None])[0]
            if chosen:
                dest = os.path.join(not_source, chosen["filename"])
                try:
                    download(chosen["url"], dest, sha256=chosen["digests"]["sha256"])
                    files.append("python/NOT-SOURCE/" + chosen["filename"])
                    note = ("no source distribution is published; this is a pure-Python wheel, "
                            "which contains the source" if pure else
                            "NO SOURCE: the project publishes no source distribution; the wheel is kept instead")
                except Exception as e:  # noqa: BLE001
                    note = "no source distribution published, and the wheel could not be fetched: %s" % e
        home = dist.metadata.get("Home-page") or ""
        for line in dist.metadata.get_all("Project-URL") or []:
            label, _, url = line.partition(",")
            if label.strip().lower() in ("source", "source code", "repository", "homepage", "home"):
                home = home or url.strip()
        if not files:
            missing.append((name, version, note or "nothing published for this version", home))
        components.append(("python", name, version, licence_of(dist), " ".join(files), note))
        inside = embedded(dist)
        if inside:
            natives.append((name, version, " ".join(inside)))
        print("  python  %-28s %-12s %s" % (name, version, "ok" if files else "MISSING"), flush=True)

    with open(os.path.join(out, "python-components.tsv"), "w", encoding="utf-8") as f:
        for row in components:
            f.write("\t".join(row) + "\n")
    with open(os.path.join(out, "embedded-native.tsv"), "w", encoding="utf-8") as f:
        for row in natives:
            f.write("\t".join(row) + "\n")
    with open(os.path.join(out, "python-missing.tsv"), "w", encoding="utf-8") as f:
        for row in missing:
            f.write("\t".join(row) + "\n")

    # The interpreter itself is not a Debian package in this image: the
    # base image builds it from python.org's source.
    version = platform.python_version()
    cpython = os.path.join(out, "cpython")
    os.makedirs(cpython, exist_ok=True)
    name = "Python-%s.tar.xz" % version
    try:
        download("https://www.python.org/ftp/python/%s/%s" % (version, name), os.path.join(cpython, name))
        print("  cpython %s ok" % version, flush=True)
    except Exception as e:  # noqa: BLE001
        with open(os.path.join(out, "python-missing.tsv"), "a", encoding="utf-8") as f:
            f.write("\t".join(("CPython", version, "could not be fetched: %s" % e,
                               "https://www.python.org/downloads/source/")) + "\n")
        print("  cpython %s MISSING: %s" % (version, e), flush=True)
    return 0


def collect_debian_snapshot(out: str, wanted: str) -> int:
    """For each "source=version" line in the file `wanted`: fetch that
    source package's files from snapshot.debian.org, which keeps every
    version Debian ever published. Lines that still fail are written to
    debian-missing.txt."""
    folder = os.path.join(out, "debian")
    os.makedirs(folder, exist_ok=True)
    still_missing = []
    with open(wanted, encoding="utf-8") as f:
        specs = [line.strip() for line in f if line.strip()]
    for spec in specs:
        name, _, version = spec.partition("=")
        try:
            listing = json.loads(fetch(
                "https://snapshot.debian.org/mr/package/%s/%s/srcfiles?fileinfo=1"
                % (urllib.request.quote(name), urllib.request.quote(version))))
            for sha1, entries in (listing.get("fileinfo") or {}).items():
                filename = os.path.basename(entries[0]["name"])
                download("https://snapshot.debian.org/file/" + sha1,
                         os.path.join(folder, filename), sha1=sha1)
            if not listing.get("fileinfo"):
                raise RuntimeError("snapshot.debian.org lists no files")
            print("  debian  %-40s from snapshot.debian.org" % spec, flush=True)
        except Exception as e:  # noqa: BLE001
            still_missing.append("%s\t%s" % (spec, e))
            print("  debian  %-40s MISSING: %s" % (spec, e), flush=True)
    with open(os.path.join(out, "debian-missing.txt"), "w", encoding="utf-8") as f:
        f.write("".join(line + "\n" for line in still_missing))
    return 0


def main(argv) -> int:
    if len(argv) >= 3 and argv[1] == "python":
        return collect_python(argv[2])
    if len(argv) >= 4 and argv[1] == "debian-snapshot":
        return collect_debian_snapshot(argv[2], argv[3])
    print("usage: source_bundle_collect.py python OUT | debian-snapshot OUT WANTED", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
