#!/usr/bin/env python3
"""Add another processor type's image to a server release.

    tools/add-release-image.py <release folder> <other release folder>

tools/release-server.sh builds the image for the machine it runs on. Run it
for the same commit on an x86_64 machine and on a 64-bit ARM one, then this
takes the image out of the second release folder and adds it to the first:
the file is copied in and its four manifest lines (image_<arch>_file, _size,
_sha256, _loaded_bytes) are added after the first image's. ./krevon-server
picks the image for the machine it runs on (image_amd64_* or image_arm64_*).

Both releases must be the same version, build, commit and image name, so
that the one manifest describes both images truthfully. Any signature of the
first manifest is removed: sign the release afterwards (it no longer matches).
SHA256SUMS, when there is one, gets the new file's line.

Nothing is uploaded; the second folder is not changed.
"""
import hashlib
import json
import os
import re
import shutil
import sys

SAME = ("version", "build", "commit", "image_ref", "schema", "transcripts")
IMAGE_KEY = re.compile(r"^image_(amd64|arm64)_(file|size|sha256|loaded_bytes)$")


def fail(msg):
    sys.exit(f"ERROR: {msg}")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def images(manifest):
    return sorted({m.group(1) for k in manifest if (m := IMAGE_KEY.match(k))})


def add(target_dir, source_dir):
    tpath = os.path.join(target_dir, "manifest.json")
    spath = os.path.join(source_dir, "manifest.json")
    for p in (tpath, spath):
        if not os.path.isfile(p):
            fail(f"{os.path.dirname(p)} is not a release folder (no manifest.json)")
    with open(tpath, encoding="utf-8") as f:
        text = f.read()
    target = json.loads(text)
    with open(spath, encoding="utf-8") as f:
        source = json.load(f)
    for key in SAME:
        if target.get(key) != source.get(key):
            fail(f"the two releases differ in {key}: {target.get(key)!r} and {source.get(key)!r}")
    new = [a for a in images(source) if a not in images(target)]
    if not new:
        fail("the second release has no image the first one lacks")
    lines = text.splitlines()
    last_image = max(i for i, line in enumerate(lines)
                     if re.match(r'\s*"image_(amd64|arm64)_', line))
    insert = []
    for arch in new:
        name = source[f"image_{arch}_file"]
        if os.path.basename(name) != name or name.startswith("."):
            fail(f"the second manifest names a file this tool won't copy: {name!r}")
        src_file = os.path.join(source_dir, name)
        if not os.path.isfile(src_file):
            fail(f"{src_file} is missing")
        size, digest = os.path.getsize(src_file), sha256(src_file)
        if size != source[f"image_{arch}_size"] or digest != source[f"image_{arch}_sha256"]:
            fail(f"{src_file} does not match its own manifest (size or checksum)")
        shutil.copyfile(src_file, os.path.join(target_dir, name))
        insert += [f'  "image_{arch}_file": "{name}",',
                   f'  "image_{arch}_size": {size},',
                   f'  "image_{arch}_sha256": "{digest}",',
                   f'  "image_{arch}_loaded_bytes": {int(source[f"image_{arch}_loaded_bytes"])},']
        sums = os.path.join(target_dir, "SHA256SUMS")
        if os.path.isfile(sums):
            with open(sums, encoding="utf-8") as f:
                kept = [l for l in f.read().splitlines() if not l.endswith("  " + name)]
            with open(sums, "w", encoding="utf-8", newline="\n") as f:
                f.write("\n".join(kept + [f"{digest}  {name}"]) + "\n")
    lines[last_image + 1:last_image + 1] = insert
    out = "\n".join(lines) + "\n"
    merged = json.loads(out)                    # still JSON, one key per line
    assert images(merged) == sorted(set(images(target)) | set(new))
    tmp = tpath + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(out)
    os.replace(tmp, tpath)
    sig = tpath + ".sig"
    if os.path.exists(sig):
        os.remove(sig)
        print("Removed manifest.json.sig: the manifest changed. Sign the release again.")
    print(f"Added the {', '.join(new)} image to {target_dir}: it now has {', '.join(images(merged))}.")
    return merged


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    add(sys.argv[1], sys.argv[2])
