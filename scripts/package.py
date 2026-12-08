#!/usr/bin/env python3
"""Build the release zip with the same layout as the Decky CLI (`decky plugin build`).

The CLI's ``zip_plugin`` only packs: LICENSE, main.py, package.json,
plugin.json, README.md, root ``*.py``, ``dist/`` (required), ``bin/``,
``py_modules/`` and the *contents* of ``defaults/`` (copied to the zip root).
Everything else (src/, tests/, scripts/, assets/, node_modules) stays out.

Usage: ``python3 scripts/package.py [--out out/]`` after ``pnpm run build``.
The zip is reproducible: fixed timestamps and sorted entries.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROOT_FILES = ("LICENSE", "main.py", "package.json", "plugin.json", "README.md")
TREES = ("dist", "bin", "py_modules")
REQUIRED_IN_ZIP = ("dist/index.js", "main.py", "plugin.json", "package.json", "LICENSE", "pwa/index.html", "pwa/app.js")
FIXED_TIME = (2020, 1, 1, 0, 0, 0)
SKIP_PARTS = {"__pycache__", ".pytest_cache"}


def collect(root: Path) -> dict[str, Path]:
    """Map archive-relative path -> source file."""
    files: dict[str, Path] = {}
    for name in ROOT_FILES:
        if (root / name).is_file():
            files[name] = root / name
    for py in root.glob("*.py"):
        files[py.name] = py
    for tree in TREES:
        base = root / tree
        if not base.is_dir():
            if tree == "dist":
                raise SystemExit("dist/ is missing: run `pnpm run build` first")
            continue
        for path in sorted(base.rglob("*")):
            if path.is_file() and not SKIP_PARTS.intersection(path.parts) and path.suffix != ".pyc":
                files[path.relative_to(root).as_posix()] = path
    defaults = root / "defaults"
    if defaults.is_dir():
        for path in sorted(defaults.rglob("*")):
            if path.is_file() and not SKIP_PARTS.intersection(path.parts):
                files[path.relative_to(defaults).as_posix()] = path
    return files


def build(root: Path, out_dir: Path) -> Path:
    plugin = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    version = json.loads((root / "package.json").read_text(encoding="utf-8"))["version"]
    folder = plugin["name"]
    files = collect(root)
    missing = [p for p in REQUIRED_IN_ZIP if p not in files]
    if missing:
        raise SystemExit(f"release would be missing: {', '.join(missing)}")
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"{folder.lower()}-v{version}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        dirs: set[str] = set()
        for rel in sorted(files):
            parts = rel.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                d = "/".join(parts[:i])
                if d not in dirs:
                    dirs.add(d)
                    info = zipfile.ZipInfo(f"{folder}/{d}/", FIXED_TIME)
                    info.external_attr = (0o40755 << 16) | 0x10
                    zf.writestr(info, b"")
            info = zipfile.ZipInfo(f"{folder}/{rel}", FIXED_TIME)
            # bin/ holds executables (the static aria2c): keep them runnable.
            info.external_attr = (0o100755 if rel.startswith("bin/") else 0o100644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, files[rel].read_bytes())
    return zip_path


def write_sha256sums(zip_path: Path) -> Path:
    """Write ``SHA256SUMS`` alongside ``zip_path`` in ``sha256sum`` format."""
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    sums_path = zip_path.parent / "SHA256SUMS"
    sums_path.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")
    return sums_path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(ROOT / "out"), help="output directory (default: out/)")
    args = ap.parse_args()
    zip_path = build(ROOT, Path(args.out))
    sums_path = write_sha256sums(zip_path)
    with zipfile.ZipFile(zip_path) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
    print(f"{zip_path} ({zip_path.stat().st_size} bytes, {len(names)} files, {sums_path.name})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
