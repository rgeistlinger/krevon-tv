#!/usr/bin/env python3
"""build-starter-pack.py — make the starter pack's zip.

    python3 tools/build-starter-pack.py                 # into dist/
    python3 tools/build-starter-pack.py --out DIR
    python3 tools/build-starter-pack.py --name          # only print the file name
    python3 tools/build-starter-pack.py --stdout > x.zip

The starter pack is an optional download from the project's site: a few
of the author's own pictures (channel logos) for people to use on their
server as they wish (2026-11-28: a package of starter assets to use
as they wish). It is a plain zip a person
unpacks. Krevon does not read it, no server fetches it, and it makes no
channels.

Its source is the folder starter-pack/ in this repository, which is not
part of the server image (.dockerignore): pack.json (name and version),
README.md (what the person who unpacks it reads), and folders of
pictures. Everything in the folder goes into the zip.

The same source always gives the same bytes. Python's standard library
only, so it runs anywhere. Nothing is uploaded.
"""
import argparse
import hashlib
import io
import json
import os
import re
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PICTURES = (".webp", ".png", ".jpg", ".jpeg")     # what a logo upload accepts
MAX_FILE_BYTES = 5 * 1024 * 1024
_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_STAMP = (2026, 1, 1, 0, 0, 0)                     # same bytes every build


class PackError(Exception):
    pass


def read_folder(source: str) -> dict:
    """{path inside the zip: bytes} for everything in the pack's folder,
    after checking it is what a pack may hold."""
    if not os.path.isdir(source):
        raise PackError(f"{source} is not a folder")
    files = {}
    for top, dirs, names in os.walk(source):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            if name.startswith("."):
                continue                            # .DS_Store and the like
            full = os.path.join(top, name)
            rel = os.path.relpath(full, source).replace(os.sep, "/")
            if os.path.islink(full):
                raise PackError(f"{rel} is a link")
            if not all(_NAME.match(part) for part in rel.lower().split("/")):
                raise PackError(f"{rel}: plain file names only (letters, digits, . _ -)")
            if os.path.getsize(full) > MAX_FILE_BYTES:
                raise PackError(f"{rel} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
            with open(full, "rb") as handle:
                files[rel] = handle.read()
    for needed in ("pack.json", "README.md"):
        if needed not in files:
            raise PackError(f"the pack has no {needed}")
    for rel in files:
        if "/" not in rel:
            if rel not in ("pack.json", "README.md"):
                raise PackError(f"{rel}: only pack.json and README.md sit at the top")
        elif not rel.lower().endswith(PICTURES):
            raise PackError(f"{rel}: a pack's folders hold pictures only "
                            f"({', '.join(PICTURES)})")
    if not any("/" in rel for rel in files):
        raise PackError("the pack holds no pictures")
    return files


def version_of(files: dict) -> str:
    try:
        meta = json.loads(files["pack.json"].decode("utf-8"))
        version = meta["version"]
    except (ValueError, KeyError, TypeError) as problem:
        raise PackError(f"pack.json: {problem}") from None
    if not isinstance(version, str) or not re.match(r"^\d+(\.\d+){1,2}$", version):
        raise PackError("pack.json: version must look like 1.0 or 1.0.2")
    return version


def build_zip(files: dict) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for rel in sorted(files):
            info = zipfile.ZipInfo(rel, date_time=_STAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            info.create_system = 3
            z.writestr(info, files[rel])
    return out.getvalue()


def main() -> int:
    ap = argparse.ArgumentParser(description="Make the Krevon starter pack zip.")
    ap.add_argument("--source", default=os.path.join(ROOT, "starter-pack"),
                    help="the pack's source folder (default: starter-pack/)")
    ap.add_argument("--out", default=os.path.join(ROOT, "dist"),
                    help="folder the zip is written into (default: dist/)")
    ap.add_argument("--name", action="store_true",
                    help="print the zip's file name and stop")
    ap.add_argument("--stdout", action="store_true",
                    help="write the zip to standard output instead of a file")
    args = ap.parse_args()

    try:
        files = read_folder(args.source)
        version = version_of(files)
        data = build_zip(files)
    except PackError as problem:
        print(f"ERROR: {problem}", file=sys.stderr)
        return 1

    name = f"krevon-starter-pack-{version}.zip"
    if args.name:
        print(name)
        return 0
    if args.stdout:
        sys.stdout.buffer.write(data)
        return 0
    os.makedirs(args.out, exist_ok=True)
    path = os.path.join(args.out, name)
    with open(path, "wb") as handle:
        handle.write(data)
    pictures = sum(1 for rel in files if "/" in rel)
    print(f"{path}: {len(data)} bytes, {pictures} pictures")
    print(f"sha256 {hashlib.sha256(data).hexdigest()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
