#!/usr/bin/env python3
"""Fetch the static Linux x86_64 ``aria2c`` that release zips bundle as ``bin/aria2c``.

Source: abcfy2/aria2-static-build (musl static build of aria2, GPL-2.0-or-later
with the OpenSSL exception), pinned to one release and checked against the
SHA-256 that GitHub publishes for the asset. Nothing is executed.

Usage: ``python3 scripts/fetch_aria2c.py`` → ``bin/aria2c`` (mode 0755).
``bin/`` is git-ignored; ``scripts/package.py`` packs it with mode 0755.
To move to a newer release, update VERSION and SHA256 together (the digest is
on the release page, or ``gh api repos/abcfy2/aria2-static-build/releases/latest``).
"""

from __future__ import annotations

import hashlib
import io
import os
import sys
import urllib.request
import zipfile
from pathlib import Path

VERSION = "1.37.0"
ASSET = "aria2-x86_64-linux-musl_static.zip"
URL = f"https://github.com/abcfy2/aria2-static-build/releases/download/{VERSION}/{ASSET}"
SHA256 = "e0a09b12ef67f35f8a8e4fdddbec851d235b7c31da549d0578bff459032b499a"
MAX_BYTES = 64 * 1024 * 1024

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "bin" / "aria2c"


def main() -> int:
    print(f"Downloading {URL}")
    req = urllib.request.Request(URL, headers={"User-Agent": "pocketscope-build"})
    with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310 - fixed https URL
        data = resp.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        print("Download is unexpectedly large; stopping", file=sys.stderr)
        return 1
    digest = hashlib.sha256(data).hexdigest()
    if digest != SHA256:
        print(f"SHA-256 mismatch: got {digest}, expected {SHA256}", file=sys.stderr)
        return 1
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        members = [m for m in zf.infolist() if not m.is_dir() and os.path.basename(m.filename) == "aria2c"]
        if len(members) != 1:
            print(f"Expected one aria2c in the zip, found {len(members)}", file=sys.stderr)
            return 1
        binary = zf.read(members[0])
    if not binary.startswith(b"\x7fELF"):
        print("aria2c in the zip is not an ELF binary", file=sys.stderr)
        return 1
    OUT.parent.mkdir(exist_ok=True)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_bytes(binary)
    os.chmod(tmp, 0o755)
    os.replace(tmp, OUT)
    print(f"{OUT} ({len(binary)} bytes, sha256 {hashlib.sha256(binary).hexdigest()})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
