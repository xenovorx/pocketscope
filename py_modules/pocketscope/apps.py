"""AppImages and Linux port bundles: install, update, roll back (Phase 9b).

* **Install** downloads a release file (or a direct link) as an ``app_install``
  job into a hidden ``.pocketscope-dl-<job>/`` folder beside its final place,
  then:

  - an AppImage is checked **without running it** (``--appimage-offset``
    would execute the download): an x86-64 ELF with the AppImage magic
    ``AI\\x01``/``AI\\x02`` at offset 8, or a SquashFS/DwarFS image right after
    the ELF's section headers. It is made executable and moved to a stable
    name, ``~/AppImages/<slug>.AppImage``, so updates never break a Steam
    shortcut.
  - a ``.tar.*``/``.zip`` port is unpacked by Phase 2's safe extractor into
    ``~/Games/Ports/<Name>/`` (a lone top folder is flattened); zips lose
    Unix modes, so ELF files and ``#!`` scripts get their ``+x`` back. A
    list of the shipped files (size + mtime) is kept to tell user data apart
    at the next update.

* **Update** keeps the path: an AppImage's old file becomes ``<file>.prev``
  (hard link, then an atomic ``os.replace``); a port is unpacked beside the
  old folder, files the user made or changed (saves, configs, a ``user/``
  folder) are copied over, then the folders swap and the old one becomes
  ``<Name>.prev``. A port without that file list (adopted) is unpacked into
  ``<Name> (<tag>)`` beside the old one and the user decides.
* **Roll back** swaps the current file/folder with its ``.prev``.
* Refused while the app runs (an AppImage runs from ``/tmp/.mount_*``, so
  ``APPIMAGE=<path>`` in ``/proc/<pid>/environ`` counts, plus exe/cwd and
  cmdline) or while a Steam game runs.
* ``apps.json`` (``0600``, atomic ``os.replace``) in the settings folder
  remembers each app. AppImages in ``~/AppImages`` that PocketScope did not
  install (e.g. Gear Lever's) are listed read-only until explicitly adopted.

Finished install/update jobs carry ``meta = {app_id, root, path, kind}``
(``kind`` ``appimage``/``port``) for the install wizard; Add to Steam stays
``POST /api/steam/shortcuts``, then ``POST /api/apps/{id}/steam-appid``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import struct
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

import aiohttp
from aiohttp import web

from .archives import archive_kind, extract_archive
from .downloads import CHUNK, PART_PREFIX, SPACE_CHECK_EVERY, check_url, game_running, safe_filename
from .files import FileError, FileManager
from .jobs import ACTIVE_STATUSES, JobCancelled, JobContext, JobManager
from .releases import ReleaseResolver, asset_pattern, filter_assets, match_pattern, parse_source
from .steam_games import clean_title, scan_executables

JOB_INSTALL = "app_install"
JOB_UPDATE = "app_update"
KINDS = ("appimage", "port")
APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
MAX_NAME = 80
MAX_MANIFEST_FILES = 200_000
MAX_DESKTOP_FILES = 2000
REPORT_INTERVAL = 0.25
GEARLEVER_FLATPAK = "it.mijorus.gearlever"

_ELF_X86_64 = 0x3E
_SQUASHFS_MAGIC = b"hsqs"
_DWARFS_MAGIC = b"DWARFS"
_ARCHIVE_MAGIC = (
    (b"PK\x03\x04", ".zip"),
    (b"\x1f\x8b", ".tar.gz"),
    (b"\xfd7zXZ\x00", ".tar.xz"),
    (b"BZh", ".tar.bz2"),
    (b"\x28\xb5\x2f\xfd", ".tar.zst"),
)


# ------------------------------------------------------------------ checks


def check_appimage(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Static AppImage check (never executes the file). Raises ``FileError``
    415 for anything but an x86-64 AppImage; returns ``{type, payload}``."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(64)
            if len(head) < 64 or head[:4] != b"\x7fELF":
                raise FileError(415, "Not an AppImage (not a Linux program)")
            if head[4] != 2 or head[5] != 1:
                raise FileError(415, "Not a 64-bit x86 AppImage (32-bit or big-endian program)")
            machine = struct.unpack_from("<H", head, 18)[0]
            if machine != _ELF_X86_64:
                raise FileError(415, "This AppImage is for another kind of processor (not x86-64)")
            magic = head[8:11]
            if magic == b"AI\x02":
                kind = 2
            elif magic == b"AI\x01":
                kind = 1
            else:
                kind = 0
            shoff = struct.unpack_from("<Q", head, 0x28)[0]
            shentsize, shnum = struct.unpack_from("<HH", head, 0x3A)
            offset = shoff + shentsize * shnum
            payload = None
            size = os.fstat(fh.fileno()).st_size
            if 64 <= offset < size:
                fh.seek(offset)
                sig = fh.read(6)
                if sig[:4] == _SQUASHFS_MAGIC:
                    payload = "squashfs"
                elif sig == _DWARFS_MAGIC:
                    payload = "dwarfs"
    except OSError as exc:
        raise FileError(500, f"Cannot read the file: {exc.strerror or exc}") from exc
    if kind == 0 and payload is None:
        raise FileError(415, "Not an AppImage (a Linux program without the AppImage marks)")
    return {"type": kind or 2, "payload": payload}


def _read_proc(path: str, limit: int = 65536) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read(limit)
    except OSError:
        return b""


def proc_snapshot(proc_dir: str = "/proc") -> list[dict[str, Any]]:
    """For each process we may read: ``APPIMAGE``, exe, cwd and argv."""
    out = []
    try:
        pids = [p for p in os.listdir(proc_dir) if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        base = f"{proc_dir}/{pid}"
        env = _read_proc(f"{base}/environ")
        appimage = ""
        for item in env.split(b"\x00"):
            if item.startswith(b"APPIMAGE="):
                appimage = item[9:].decode("utf-8", "replace")
                break
        links = {}
        for name in ("exe", "cwd"):
            try:
                links[name] = os.readlink(f"{base}/{name}")
            except OSError:
                links[name] = ""
        argv = [a.decode("utf-8", "replace") for a in _read_proc(f"{base}/cmdline", 8192).split(b"\x00") if a]
        if appimage or links["exe"] or argv:
            out.append({"appimage": appimage, "exe": links["exe"], "cwd": links["cwd"], "argv": argv})
    return out


def _under(path: str, folder: str) -> bool:
    return bool(path) and (path == folder or path.startswith(folder.rstrip("/") + "/"))


def path_in_use(path: Path, snapshot: list[dict[str, Any]]) -> bool:
    """True if a process runs the AppImage ``path`` or anything in the folder
    ``path``."""
    real = os.path.realpath(path)
    raw = str(path)
    if path.is_dir():
        return any(
            _under(p["exe"], real) or _under(p["cwd"], real) or any(_under(a, real) for a in p["argv"][:4])
            for p in snapshot
        )
    names = {real, raw}
    return any(
        p["appimage"] in names or p["exe"] in names or any(a in names for a in p["argv"][:4]) for p in snapshot
    )


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48].strip("-")
    return slug or "app"


def _clean_app_name(name: Any) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]", "", str(name or "")).strip()
    return text[:MAX_NAME]


def _restore_exec_bits(folder: Path) -> int:
    """Zips drop Unix modes: give ELF programs and ``#!`` scripts ``+x``."""
    fixed = 0
    for root, _dirs, files in os.walk(folder, followlinks=False):
        for name in files:
            p = os.path.join(root, name)
            try:
                st = os.lstat(p)
                if not stat.S_ISREG(st.st_mode) or st.st_mode & stat.S_IXUSR:
                    continue
                with open(p, "rb") as fh:
                    head = fh.read(4)
                if head == b"\x7fELF" or head[:2] == b"#!":
                    os.chmod(p, st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                    fixed += 1
            except OSError:
                continue
    return fixed


def file_manifest(folder: Path) -> dict[str, list[int]] | None:
    """``{rel: [size, mtime_ns]}`` of the files in ``folder``, or None when it
    is too big to keep."""
    out: dict[str, list[int]] = {}
    for root, _dirs, files in os.walk(folder, followlinks=False):
        for name in files:
            p = os.path.join(root, name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            out[os.path.relpath(p, folder)] = [st.st_size, st.st_mtime_ns]
            if len(out) > MAX_MANIFEST_FILES:
                return None
    return out


def user_files(folder: Path, manifest: dict[str, list[int]]) -> tuple[list[str], list[str]]:
    """Files (and empty folders) in a port folder that the user made or
    changed since it was installed: ``(files, dirs)`` relative paths."""
    files: list[str] = []
    dirs: list[str] = []
    real = os.path.realpath(folder)
    for root, subdirs, names in os.walk(folder, followlinks=False):
        rel_root = os.path.relpath(root, folder)
        if not subdirs and not names and rel_root != ".":
            dirs.append(rel_root)
        for name in names:
            p = os.path.join(root, name)
            rel = os.path.relpath(p, folder)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                target = os.path.realpath(p)
                if not _under(target, real):
                    continue  # a link out of the folder is not carried over
            elif not stat.S_ISREG(st.st_mode):
                continue
            known = manifest.get(rel)
            if known is None or known != [st.st_size, st.st_mtime_ns]:
                files.append(rel)
    return files, dirs


def carry_over(old: Path, new: Path, files: list[str], dirs: list[str]) -> int:
    """Copy the user's files from ``old`` into ``new`` (theirs win)."""
    copied = 0
    for rel in dirs:
        (new / rel).mkdir(parents=True, exist_ok=True)
    for rel in files:
        src = old / rel
        dst = new / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_dir() and not dst.is_symlink():
            shutil.rmtree(dst)
        elif dst.exists() or dst.is_symlink():
            dst.unlink()
        if src.is_symlink():
            os.symlink(os.readlink(src), dst)
        else:
            shutil.copy2(src, dst)
        copied += 1
    return copied


def lone_appimage(folder: Path) -> Path | None:
    """The AppImage of an archive that only wraps one (shadPS4 zips its
    AppImage): one ``*.AppImage`` at the top and no subfolders."""
    try:
        entries = list(folder.iterdir())
    except OSError:
        return None
    if any(p.is_dir() for p in entries):
        return None
    found = [p for p in entries if p.name.lower().endswith(".appimage") and p.is_file() and not p.is_symlink()]
    return found[0] if len(found) == 1 else None


def _tree_bytes(paths: list[Path]) -> int:
    total = 0
    for p in paths:
        try:
            if not p.is_symlink():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def _rmtree_staging(path: Path) -> None:
    if path.name.startswith(PART_PREFIX) and path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)


def _unique_path(parent: Path, name: str, *, case_insensitive: bool = False) -> Path:
    """``parent/name`` or ``name-2``…; a file ``stem.ext`` keeps its ext."""
    stem, ext = (name[: -len(".AppImage")], ".AppImage") if name.endswith(".AppImage") else (name, "")
    try:
        taken = {n.lower() for n in os.listdir(parent)} if case_insensitive else None
    except OSError:
        taken = set()
    idx = 1
    while True:
        cand = name if idx == 1 else (f"{stem}-{idx}{ext}" if ext else f"{stem} ({idx})")
        p = parent / cand
        clash = (cand.lower() in taken) if taken is not None else False
        if not clash and not p.exists() and not p.is_symlink():
            return p
        idx += 1


# --------------------------------------------------------------- the store


class AppStore:
    """``apps.json``: ``{version, apps: [...]}``, 0600, atomic replace."""

    def __init__(self, state_dir: Path, logger: logging.Logger) -> None:
        self.dir = Path(state_dir)
        self.path = self.dir / "apps.json"
        self.manifest_dir = self.dir / "app-files"
        self.logger = logger
        self.apps: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            self.logger.warning("Ignoring unreadable apps.json: %s", exc)
            return
        for app in raw.get("apps", []) if isinstance(raw, dict) else []:
            if isinstance(app, dict) and APP_ID_RE.match(str(app.get("id", ""))) and app.get("kind") in KINDS:
                self.apps[app["id"]] = app

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "apps": sorted(self.apps.values(), key=lambda a: a["id"])}
        fd, tmp = tempfile.mkstemp(prefix=".apps.", suffix=".tmp", dir=str(self.dir))
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=1)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def new_id(self, name: str, reserved: set[str] | frozenset[str] = frozenset()) -> str:
        base = slugify(name)
        cand, idx = base, 2
        while cand in self.apps or cand in reserved:
            cand = f"{base}-{idx}"
            idx += 1
        return cand

    def get(self, app_id: str) -> dict[str, Any]:
        if not APP_ID_RE.match(str(app_id or "")):
            raise FileError(400, "Invalid app id")
        app = self.apps.get(app_id)
        if app is None:
            raise FileError(404, "App not found")
        return app

    # Port file lists live beside apps.json (they can be big).
    def _manifest_path(self, app_id: str, prev: bool = False) -> Path:
        return self.manifest_dir / f"{app_id}{'.prev' if prev else ''}.json"

    def read_manifest(self, app_id: str, prev: bool = False) -> dict[str, list[int]] | None:
        try:
            data = json.loads(self._manifest_path(app_id, prev).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def write_manifest(self, app_id: str, manifest: dict[str, list[int]] | None, prev: bool = False) -> None:
        path = self._manifest_path(app_id, prev)
        if manifest is None:
            path.unlink(missing_ok=True)
            return
        self.manifest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".m.", suffix=".tmp", dir=str(self.manifest_dir))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, separators=(",", ":"))
        os.replace(tmp, path)

    def swap_manifests(self, app_id: str) -> None:
        cur, prev = self.read_manifest(app_id), self.read_manifest(app_id, prev=True)
        self.write_manifest(app_id, prev)
        self.write_manifest(app_id, cur, prev=True)

    def drop_manifests(self, app_id: str) -> None:
        for prev in (False, True):
            self._manifest_path(app_id, prev).unlink(missing_ok=True)


# ------------------------------------------------------------- the manager


class AppManager:
    def __init__(
        self,
        files: FileManager,
        jobs: JobManager,
        downloads: Any,
        state_dir: Path,
        *,
        resolver: ReleaseResolver | None = None,
        home: Path | None = None,
        proc_dir: str = "/proc",
        game_check: Callable[[], bool] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.files = files
        self.jobs = jobs
        self.downloads = downloads
        self.logger = logger or logging.getLogger("pocketscope.apps")
        self.resolver = resolver or ReleaseResolver(downloads.blocked, logger=self.logger)
        self.home = Path(home) if home is not None else files.home
        self.proc_dir = proc_dir
        self.game_check = game_check or (lambda: game_running(proc_dir))
        self.store = AppStore(Path(state_dir), self.logger)
        self._busy: dict[str, str] = {}  # app id -> job id of its update
        self._reserved: set[str] = set()  # ids of installs not saved yet
        for kind in (JOB_INSTALL, JOB_UPDATE):
            self.jobs.removers[kind] = self._discard

    # ---------------------------------------------------------- plumbing

    @property
    def appimage_dir(self) -> Path:
        return self.home / "AppImages"

    @property
    def ports_dir(self) -> Path:
        return self.home / "Games" / "Ports"

    def _loc(self, path: Path) -> dict[str, str] | None:
        loc = self.files.locate(path)
        return {"root": loc[0], "path": loc[1]} if loc else None

    @staticmethod
    def _discard(job: dict[str, Any]) -> None:
        for p in job.get("_partial") or []:
            _rmtree_staging(Path(p))

    def _dest_dir(self, kind_hint: str, root: str, rel: str) -> Path:
        if root:
            _, dest = self.files.resolve_safe_path(root, rel)
            if not dest.is_dir():
                raise FileError(400, "Pick a folder to install into")
            return dest
        dest = self.appimage_dir if kind_hint == "appimage" else self.ports_dir
        try:
            dest.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise FileError(500, f"Cannot create {dest.name}: {exc.strerror or exc}") from exc
        if self._loc(dest) is None:
            raise FileError(400, "Pick a folder to install into")
        return Path(os.path.realpath(dest))

    def _public(self, app: dict[str, Any], snapshot: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        path = Path(app["path"])
        prev = path.with_name(path.name + ".prev")
        out = {k: app.get(k) for k in (
            "id", "name", "kind", "path", "source_type", "repo", "source_url", "asset_pattern", "current_tag",
            "sha256", "steam_appid", "updated_at", "installed_at", "prev_tag", "latest_tag", "checked_at",
            "update_status", "update_asset", "exe",
        )}
        out["loc"] = self._loc(path)
        out["exists"] = path.exists()
        out["has_prev"] = prev.exists() and not prev.is_symlink()
        out["can_update"] = app.get("source_type") in ("github", "gitlab", "forgejo")
        out["exe_loc"] = self._loc(Path(app["exe"])) if app.get("exe") else None
        if snapshot is not None:
            out["running"] = out["exists"] and path_in_use(path, snapshot)
        busy = self._busy.get(app["id"])
        out["job_id"] = busy
        return out

    def _check_idle(self, app: dict[str, Any], *, games: bool = True) -> None:
        if app["id"] in self._busy:
            raise FileError(409, "An update of this app is already running")
        snapshot = proc_snapshot(self.proc_dir)
        if path_in_use(Path(app["path"]), snapshot):
            raise FileError(409, f"{app['name']} is running: close it first")
        if games and self.game_check():
            raise FileError(409, "A game is running: try again after it closes")

    # ------------------------------------------------------------- list

    def list(self) -> dict[str, Any]:
        snapshot = proc_snapshot(self.proc_dir)
        apps = [self._public(a, snapshot) for a in sorted(self.store.apps.values(), key=lambda a: a["name"].lower())]
        return {"apps": apps, "external": self.external_appimages()}

    def _desktop_entries(self) -> dict[str, dict[str, str]]:
        """realpath of an AppImage → its ``.desktop`` file and version."""
        out: dict[str, dict[str, str]] = {}
        folder = self.home / ".local" / "share" / "applications"
        try:
            names = sorted(n for n in os.listdir(folder) if n.endswith(".desktop"))[:MAX_DESKTOP_FILES]
        except OSError:
            return out
        for name in names:
            text = _read_proc(str(folder / name), 16384).decode("utf-8", "replace")
            fields: dict[str, str] = {}
            for line in text.splitlines():
                key, sep, val = line.partition("=")
                if sep and key in ("Exec", "TryExec", "X-AppImage-Version") and key not in fields:
                    fields[key] = val.strip()
            target = fields.get("TryExec", "")
            if not target:
                for word in fields.get("Exec", "").split():
                    if word.lower().endswith(".appimage"):
                        target = word.strip("\"'")
                        break
            if target.lower().endswith(".appimage"):
                out[os.path.realpath(target)] = {"desktop": name, "version": fields.get("X-AppImage-Version", "")}
        return out

    def gearlever_installed(self) -> bool:
        return (self.home / ".var" / "app" / GEARLEVER_FLATPAK).is_dir() or bool(shutil.which("gearlever"))

    def external_appimages(self) -> list[dict[str, Any]]:
        """AppImages in ``~/AppImages`` and ``~/Applications`` that PocketScope
        does not manage: read-only until adopted."""
        tracked = {os.path.realpath(a["path"]) for a in self.store.apps.values()}
        entries = self._desktop_entries()
        gearlever = self.gearlever_installed()
        out = []
        for folder in (self.appimage_dir, self.home / "Applications"):
            try:
                names = sorted(os.listdir(folder))
            except OSError:
                continue
            for name in names:
                if not name.lower().endswith(".appimage") or name.startswith("."):
                    continue
                p = folder / name
                real = os.path.realpath(p)
                if real in tracked or not os.path.isfile(real):
                    continue
                entry = entries.get(real)
                managed = ("gearlever" if gearlever else "desktop") if entry else None
                out.append(
                    {
                        "name": name,
                        "loc": self._loc(p),
                        "size": os.path.getsize(real),
                        "managed_by": managed,
                        "version": entry["version"] if entry else "",
                    }
                )
        return out

    # ---------------------------------------------------------- resolve

    async def resolve(self, url: str) -> dict[str, Any]:
        return await self.resolver.resolve(url)

    async def _pick_asset(self, url: str, asset_name: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
        """(source, asset, release) for an install: the server re-resolves, so
        the phone only names a file of the release, never a download URL."""
        res = await self.resolver.resolve(url)
        assets = res["assets"]
        name = asset_name or res.get("recommended") or ""
        asset = next((a for a in assets if a["name"] == name), None)
        if asset is None:
            raise FileError(404 if asset_name else 400,
                            "That file is not in the release" if asset_name else "No Linux file in this release")
        if not asset["installable"]:
            raise FileError(400, "This is a Flatpak file: install it from the Flatpak section")
        return res["source"], asset, res["release"]

    # ---------------------------------------------------------- install

    async def install(self, url: str, asset_name: str = "", name: str = "", root: str = "", rel: str = "") -> dict[str, Any]:
        source, asset, release = await self._pick_asset(url, asset_name)
        kind_hint = "appimage" if asset["kind"] == "appimage" else "port"
        dest = self._dest_dir(kind_hint, root, rel)
        self.files.check_free_space(dest, int(asset.get("size") or 0))
        default = source["repo"].rsplit("/", 1)[-1] if source["repo"] else clean_title(re.sub(r"\.(appimage|zip|tar.*)$", "", asset["name"], flags=re.I))
        app_name = _clean_app_name(name) or _clean_app_name(default) or "App"
        loc = self._loc(dest) or {"root": "", "path": ""}
        job = self.jobs.create(
            JOB_INSTALL,
            f"Install {app_name}",
            root=loc["root"],
            path=loc["path"],
            target=loc["path"],
            meta={"app_id": None, "kind": None, "root": None, "path": None, "pausable": False},
        )
        info = {
            "name": app_name,
            "dest": str(dest),
            "source": source,
            "asset": asset,
            "tag": (release or {}).get("tag", ""),
            "user_dest": bool(root),
        }

        async def runner(ctx: JobContext) -> dict[str, Any]:
            return await self._install_body(ctx, info)

        return self.jobs.run_job(job["id"], runner)

    async def _download(self, ctx: JobContext, asset: dict[str, Any], staging: Path) -> tuple[Path, str]:
        """Stream ``asset`` into ``staging``; returns (file, sha256). Shares the
        downloads' SSRF guard, CA bundle, speed cap and game throttle."""
        url = check_url(str(asset["url"]), self.downloads.blocked)
        name = safe_filename(asset["name"], fallback="download")
        target = staging / name
        digest = hashlib.sha256()
        have = 0
        ctx.update(detail="Connecting…")
        self.downloads._begin(ctx.job_id, False)
        try:
            async with self.downloads._session() as session:
                resp = await self.downloads._open(session, url, {})
                async with resp:
                    if resp.status != 200:
                        raise FileError(502, f"Download failed: HTTP {resp.status} {resp.reason or ''}".strip())
                    total = resp.content_length or int(asset.get("size") or 0)
                    if total:
                        self.files.check_free_space(staging, total)
                    if asset.get("kind") == "unknown":
                        cd = resp.content_disposition.filename if resp.content_disposition else None
                        if cd:
                            target = staging / safe_filename(cd, fallback=name)
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
                    last = 0.0
                    next_check = SPACE_CHECK_EVERY
                    ctx.update(detail="Downloading", bytes_total=total)
                    with os.fdopen(fd, "wb") as fh:
                        async for chunk in resp.content.iter_chunked(CHUNK):
                            ctx.check_cancel()
                            await self.downloads.limiter.consume(len(chunk))
                            fh.write(chunk)
                            digest.update(chunk)
                            have += len(chunk)
                            if have >= next_check:
                                self.files.check_free_space(staging)
                                next_check = have + SPACE_CHECK_EVERY
                            now = time.monotonic()
                            if now - last >= REPORT_INTERVAL:
                                last = now
                                ctx.update(bytes_done=have, bytes_total=total,
                                           percent=(have * 100 // total) if total else 0)
                        ctx.check_cancel()
                        fh.flush()
                        os.fsync(fh.fileno())
                    if total and have < total:
                        raise FileError(502, f"Connection closed early ({have} of {total} bytes)")
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if ctx.cancelled:
                raise JobCancelled() from exc
            raise FileError(502, f"Download failed: {exc or type(exc).__name__}") from exc
        finally:
            self.downloads._end(ctx.job_id)
        sha = digest.hexdigest()
        want = asset.get("sha256")
        if want and want != sha:
            raise FileError(502, "The download is damaged (its SHA-256 does not match the release)")
        ctx.update(bytes_done=have, bytes_total=have, percent=100, detail="Checking…")
        ctx.log(f"Downloaded {target.name} ({have} bytes, sha256 {sha[:12]}…)")
        return target, sha

    @staticmethod
    def _sniff(path: Path) -> str:
        """``appimage`` / ``archive`` from the bytes; renames an archive
        without a known suffix so the extractor recognises it."""
        head = _read_proc(str(path), 8)
        if head[:4] == b"\x7fELF":
            return "appimage"
        if archive_kind(path.name):
            return "archive"
        for magic, ext in _ARCHIVE_MAGIC:
            if head.startswith(magic):
                path.rename(path.with_name(path.name + ext))
                return "archive"
        raise FileError(415, "Not an AppImage or a Linux game archive (.tar.*, .zip)")

    def _staging(self, ctx: JobContext, parent: Path) -> Path:
        staging = parent / f"{PART_PREFIX}{ctx.job_id}"
        staging.mkdir(mode=0o700, exist_ok=True)
        raw = self.jobs.raw(ctx.job_id)
        if raw is not None:
            raw["_partial"] = [str(staging)]
        ctx.update(_cleanup=str(staging))
        return staging

    async def _install_body(self, ctx: JobContext, info: dict[str, Any]) -> dict[str, Any]:
        dest = Path(info["dest"])
        staging = self._staging(ctx, dest)
        app_id = ""
        try:
            file, sha = await self._download(ctx, info["asset"], staging)
            ctx.check_cancel()
            kind = await asyncio.to_thread(self._sniff, file)
            downloaded_kind = kind
            file = next(p for p in staging.iterdir() if p.is_file())  # after a possible rename
            app_id = self.store.new_id(info["name"], self._reserved)
            self._reserved.add(app_id)
            if kind == "archive":
                folder = await self._unpack_port(ctx, file, staging)
                lone = await asyncio.to_thread(lone_appimage, folder)
                if lone is not None:
                    ctx.log(f"The archive only holds an AppImage: {lone.name}")
                    file, kind = lone, "appimage"
                    if not info["user_dest"]:
                        dest = self._dest_dir("appimage", "", "")
            if kind == "appimage":
                await asyncio.to_thread(check_appimage, file)
                final = await asyncio.to_thread(self._place_appimage, file, dest, app_id)
                exe = None
                record_kind = "appimage"
            else:
                ctx.check_cancel()
                final = _unique_path(dest, safe_filename(info["name"], fallback=app_id))
                manifest = await asyncio.to_thread(file_manifest, folder)
                os.rename(folder, final)
                self.store.write_manifest(app_id, manifest)
                exe = await asyncio.to_thread(self._best_exe, final, info["name"])
                record_kind = "port"
        except BaseException:
            if app_id:
                self._reserved.discard(app_id)
            raise
        finally:
            await asyncio.to_thread(_rmtree_staging, staging)
        self._reserved.discard(app_id)
        now = time.time()
        source = info["source"]
        record = {
            "id": app_id,
            "name": info["name"],
            "kind": record_kind,
            "path": str(final),
            "source_type": source["type"],
            "source_url": source["url"],
            "repo": source["repo"],
            "host": source["host"],
            "asset_pattern": asset_pattern(info["asset"]["name"]) if source["type"] != "direct" else "",
            "asset_kind": downloaded_kind,
            "current_tag": info["tag"],
            "sha256": sha,
            "steam_appid": None,
            "installed_at": now,
            "updated_at": now,
            "prev_tag": None,
            "exe": exe,
        }
        self.store.apps[app_id] = record
        self.store.save()
        ctx.log(f"Installed {record['name']} → {final}")
        return self._finish_fields(record, f"→ {final.name}")

    def _finish_fields(self, app: dict[str, Any], detail: str) -> dict[str, Any]:
        loc = self._loc(Path(app["path"])) or {"root": "", "path": ""}
        parent = self._loc(Path(app["path"]).parent) or loc
        meta = {"app_id": app["id"], "root": loc["root"], "path": loc["path"], "kind": app["kind"]}
        if app.get("exe"):
            meta["exe"] = self._loc(Path(app["exe"]))
        return {"detail": detail, "target": parent["path"], "meta": meta}

    def _place_appimage(self, file: Path, dest: Path, app_id: str) -> Path:
        os.chmod(file, 0o755)
        final = _unique_path(dest, f"{app_id}.AppImage", case_insensitive=True)
        shutil.move(str(file), str(final))  # a rename, unless the archive was unpacked on another drive
        return final

    async def _unpack_port(self, ctx: JobContext, archive: Path, staging: Path) -> Path:
        out = await extract_archive(self.files, archive, staging, "folder", ctx)
        ctx.update(_cleanup=str(staging))  # the extractor pointed it at its own folder
        archive.unlink(missing_ok=True)
        entries = [p for p in out.iterdir()]
        if len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink():
            out = entries[0]  # a lone top folder: its contents are the port
        fixed = await asyncio.to_thread(_restore_exec_bits, out)
        if fixed:
            ctx.log(f"Made {fixed} program file(s) executable again")
        return out

    @staticmethod
    def _best_exe(folder: Path, name: str) -> str | None:
        cands = scan_executables(folder, name, kinds={"linux"}, limit=1)
        return cands[0]["path"] if cands else None

    # ------------------------------------------------------- updates

    async def check_updates(self, app_id: str = "") -> dict[str, Any]:
        """On demand only. One app, or every app with a release source."""
        apps = [self.store.get(app_id)] if app_id else list(self.store.apps.values())
        results = []
        for app in apps:
            results.append(await self._check_one(app))
        self.store.save()
        return {"results": results}

    async def _check_one(self, app: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"id": app["id"], "current_tag": app.get("current_tag") or ""}
        if app.get("source_type") not in ("github", "gitlab", "forgejo"):
            out["status"] = "no_source"
            return out
        try:
            src = parse_source(app["source_url"], self.resolver.blocked)
            rel = await self.resolver.release(src, tag="", fresh=True)
        except FileError as exc:
            out.update(status="error", error=exc.message)
            return out
        latest = rel["tag"]
        asset, choices = self._update_asset(app, rel)
        app["latest_tag"] = latest
        app["checked_at"] = time.time()
        if not app.get("current_tag"):
            status = "unknown"
        elif latest == app["current_tag"]:
            status = "up_to_date"
        else:
            status = "update"
        app["update_status"] = status
        app["update_asset"] = asset["name"] if asset else None
        out.update(status=status, latest_tag=latest, asset=asset["name"] if asset else None,
                   choices=[c["name"] for c in choices] if asset is None else [])
        return out

    @staticmethod
    def _update_asset(app: dict[str, Any], rel: dict[str, Any]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """The file of ``rel`` that replaces this app: the one matching the
        stored pattern, else the only candidate of the same kind."""
        want = app.get("asset_kind") or ("appimage" if app["kind"] == "appimage" else "archive")
        cands = [a for a in filter_assets(rel["assets"]) if a["kind"] == want]
        matching = [a for a in cands if match_pattern(app.get("asset_pattern") or "", a["name"])]
        if len(matching) == 1:
            return matching[0], cands
        if not matching and len(cands) == 1:
            return cands[0], cands
        return None, cands

    async def update(self, app_id: str, asset_name: str = "") -> dict[str, Any]:
        app = self.store.get(app_id)
        if app.get("source_type") not in ("github", "gitlab", "forgejo"):
            raise FileError(400, "This app has no release source to update from")
        await asyncio.to_thread(self._check_idle, app)
        if app_id in self._busy:
            raise FileError(409, "An update of this app is already running")
        self._busy[app_id] = ""  # reserved until the job starts (or this fails)
        try:
            return await self._start_update(app, asset_name)
        except BaseException:
            if not self._busy.get(app_id):
                self._busy.pop(app_id, None)
            raise

    async def _start_update(self, app: dict[str, Any], asset_name: str) -> dict[str, Any]:
        app_id = app["id"]
        src = parse_source(app["source_url"], self.resolver.blocked)
        rel = await self.resolver.release(src, tag="")
        if asset_name:
            asset = next((a for a in filter_assets(rel["assets"]) if a["name"] == asset_name and a["installable"]), None)
            if asset is None:
                raise FileError(404, "That file is not in the latest release")
        else:
            asset, choices = self._update_asset(app, rel)
            if asset is None:
                raise FileError(409, "Pick the file to update with", {"choices": [c["name"] for c in choices]})
        path = Path(app["path"])
        if not path.exists():
            raise FileError(404, "The installed app is missing: install it again")
        self.files.check_free_space(path.parent, int(asset.get("size") or 0))
        loc = self._loc(path.parent) or {"root": "", "path": ""}
        job = self.jobs.create(
            JOB_UPDATE,
            f"Update {app['name']} to {rel['tag']}",
            root=loc["root"],
            path=loc["path"],
            target=loc["path"],
            meta={"app_id": app_id, "kind": app["kind"], "root": None, "path": None, "pausable": False},
        )
        self._busy[app_id] = job["id"]

        async def runner(ctx: JobContext) -> dict[str, Any]:
            try:
                return await self._update_body(ctx, app, asset, rel["tag"])
            finally:
                self._busy.pop(app_id, None)

        return self.jobs.run_job(job["id"], runner)

    async def _update_body(self, ctx: JobContext, app: dict[str, Any], asset: dict[str, Any], tag: str) -> dict[str, Any]:
        path = Path(app["path"])
        staging = self._staging(ctx, path.parent)
        try:
            file, sha = await self._download(ctx, asset, staging)
            ctx.check_cancel()
            kind = await asyncio.to_thread(self._sniff, file)
            downloaded_kind = kind
            file = next(p for p in staging.iterdir() if p.is_file())
            if kind == "archive" and app["kind"] == "appimage":
                lone = await asyncio.to_thread(lone_appimage, await self._unpack_port(ctx, file, staging))
                if lone is None:
                    raise FileError(415, "The new archive does not hold just an AppImage")
                file, kind = lone, "appimage"
            if (kind == "appimage") != (app["kind"] == "appimage"):
                raise FileError(415, "The new file is a different kind of app than the installed one")
            # The app may have been started during the download.
            await asyncio.to_thread(self._check_idle_now, app)
            if app["kind"] == "appimage":
                await asyncio.to_thread(check_appimage, file)
                await asyncio.to_thread(self._swap_in_appimage, file, path)
                detail = f"Updated to {tag}"
            else:
                new = await self._unpack_port(ctx, file, staging)
                detail, side = await self._swap_in_port(ctx, app, new, path, tag)
                if side is not None:
                    # Nothing replaced: the record stays on the old version.
                    loc = self._loc(side) or {"root": "", "path": ""}
                    return {"detail": detail, "target": (self._loc(path.parent) or loc)["path"],
                            "meta": {"app_id": app["id"], "kind": "port", "mode": "side_by_side", **loc}}
        finally:
            await asyncio.to_thread(_rmtree_staging, staging)
        app.update(prev_tag=app.get("current_tag"), prev_sha256=app.get("sha256"), current_tag=tag, sha256=sha,
                   updated_at=time.time(), update_status="up_to_date", latest_tag=tag,
                   asset_pattern=asset_pattern(asset["name"]), asset_kind=downloaded_kind)
        if app["kind"] == "port":
            app["exe"] = await asyncio.to_thread(self._best_exe, path, app["name"])
        self.store.save()
        ctx.log(f"Updated {app['name']} to {tag}")
        return self._finish_fields(app, detail)

    def _check_idle_now(self, app: dict[str, Any]) -> None:
        if path_in_use(Path(app["path"]), proc_snapshot(self.proc_dir)):
            raise FileError(409, f"{app['name']} was started meanwhile: close it and update again")
        if self.game_check():
            raise FileError(409, "A game was started meanwhile: update again after it closes")

    @staticmethod
    def _swap_in_appimage(new: Path, current: Path) -> None:
        """``current`` → ``current.prev``, ``new`` → ``current``, with no
        moment where ``current`` is missing (hard link + ``os.replace``)."""
        os.chmod(new, 0o755)
        prev = current.with_name(current.name + ".prev")
        if prev.exists() or prev.is_symlink():
            prev.unlink()
        try:
            os.link(current, prev, follow_symlinks=False)
        except OSError:
            # No hard links (exFAT/FAT): a plain rename, briefly without the file.
            os.rename(current, prev)
        os.replace(new, current)

    async def _swap_in_port(
        self, ctx: JobContext, app: dict[str, Any], new: Path, current: Path, tag: str
    ) -> tuple[str, Path | None]:
        """Returns ``(detail, side)``; ``side`` is set when the new version was
        only unpacked beside the old one."""
        manifest = self.store.read_manifest(app["id"])
        new_manifest = await asyncio.to_thread(file_manifest, new)
        if manifest is None:
            # Can't tell the user's files from the port's: let the user decide.
            side = _unique_path(current.parent, safe_filename(f"{current.name} ({tag})", fallback=app["id"]))
            os.rename(new, side)
            ctx.log(f"No file list for {current.name}: unpacked the new version into {side.name}")
            return f"New version unpacked into {side.name}: move your saves over yourself", side
        files, dirs = await asyncio.to_thread(user_files, current, manifest)
        need = await asyncio.to_thread(_tree_bytes, [current / f for f in files])
        self.files.check_free_space(current.parent, need)
        copied = await asyncio.to_thread(carry_over, current, new, files, dirs)
        if copied:
            ctx.log(f"Kept {copied} file(s) of yours: " + ", ".join(files[:5]) + (" …" if len(files) > 5 else ""))
        prev = current.with_name(current.name + ".prev")
        if prev.is_dir() and not prev.is_symlink():
            await asyncio.to_thread(shutil.rmtree, prev)
        elif prev.exists() or prev.is_symlink():
            prev.unlink()
        os.rename(current, prev)
        try:
            os.rename(new, current)
        except OSError:
            os.rename(prev, current)
            raise
        self.store.write_manifest(app["id"], manifest, prev=True)
        self.store.write_manifest(app["id"], new_manifest)
        return f"Updated to {tag}, kept {copied} file(s) of yours", None

    async def rollback(self, app_id: str) -> dict[str, Any]:
        app = self.store.get(app_id)
        await asyncio.to_thread(self._check_idle, app)
        path = Path(app["path"])
        prev = path.with_name(path.name + ".prev")
        if not (prev.exists() and not prev.is_symlink()) or not path.exists():
            raise FileError(404, "There is no earlier version to go back to")
        if prev.is_dir() != path.is_dir():
            raise FileError(409, "The earlier version is a different kind of app")
        if app["kind"] == "appimage":
            await asyncio.to_thread(check_appimage, prev)
        await asyncio.to_thread(self._swap, path, prev)
        if app["kind"] == "port":
            self.store.swap_manifests(app_id)
            app["exe"] = await asyncio.to_thread(self._best_exe, path, app["name"])
        app["current_tag"], app["prev_tag"] = app.get("prev_tag"), app.get("current_tag")
        app["sha256"], app["prev_sha256"] = app.get("prev_sha256"), app.get("sha256")
        app["updated_at"] = time.time()
        app["update_status"] = None
        self.store.save()
        return {"ok": True, "app": self._public(app)}

    @staticmethod
    def _swap(path: Path, prev: Path) -> None:
        """Swap ``path`` and ``path.prev`` (rolling back twice rolls forward)."""
        tmp = path.with_name(f"{PART_PREFIX}swap-{os.getpid()}-{path.name}")
        os.rename(path, tmp)
        try:
            os.rename(prev, path)
        except OSError:
            os.rename(tmp, path)
            raise
        os.rename(tmp, prev)

    # ------------------------------------------------- adopt / remove

    async def adopt(self, root: str, rel: str, name: str = "", source_url: str = "", force: bool = False) -> dict[str, Any]:
        _, path = self.files.resolve_safe_path(root, rel)
        if path.is_dir():
            kind = "port"
        elif path.is_file():
            await asyncio.to_thread(check_appimage, path)
            kind = "appimage"
        else:
            raise FileError(404, "Not found")
        real = os.path.realpath(path)
        if any(os.path.realpath(a["path"]) == real for a in self.store.apps.values()):
            raise FileError(409, "PocketScope already manages this app")
        if kind == "appimage" and not force:
            entry = (await asyncio.to_thread(self._desktop_entries)).get(real)
            if entry and self.gearlever_installed():
                raise FileError(409, "Gear Lever manages this AppImage: adopting it means both may update it",
                                {"managed_by": "gearlever"})
        src: dict[str, Any] = {"type": "direct", "url": "", "repo": "", "host": ""}
        if source_url:
            src = parse_source(source_url, self.resolver.blocked)
            if src["type"] != "direct":
                await self.resolver.release(src, tag="")  # the link must lead to a release
        stem = path.name if kind == "port" else re.sub(r"\.appimage$", "", path.name, flags=re.I)
        app_name = _clean_app_name(name) or _clean_app_name(clean_title(stem)) or stem
        app_id = self.store.new_id(app_name, self._reserved)
        now = time.time()
        record = {
            "id": app_id,
            "name": app_name,
            "kind": kind,
            "path": real,
            "source_type": src["type"] if source_url else "none",
            "source_url": src.get("url", "") if source_url else "",
            "repo": src.get("repo", ""),
            "host": src.get("host", ""),
            "asset_pattern": "",
            "current_tag": "",
            "sha256": None,
            "steam_appid": None,
            "installed_at": now,
            "updated_at": now,
            "prev_tag": None,
            "adopted": True,
            "exe": await asyncio.to_thread(self._best_exe, Path(real), app_name) if kind == "port" else None,
        }
        self.store.apps[app_id] = record
        self.store.save()
        return {"ok": True, "app": self._public(record)}

    async def remove(self, app_id: str, delete_files: bool = False) -> dict[str, Any]:
        app = self.store.get(app_id)
        await asyncio.to_thread(self._check_idle, app, games=False)
        trashed = []
        if delete_files:
            path = Path(app["path"])
            for p in (path, path.with_name(path.name + ".prev")):
                if p.exists() or p.is_symlink():
                    res = await asyncio.to_thread(self.files.trash, p)
                    trashed.append(res)
        self.store.apps.pop(app_id, None)
        self.store.drop_manifests(app_id)
        self.store.save()
        return {"ok": True, "steam_appid": app.get("steam_appid"), "trashed": trashed}

    def set_steam_appid(self, app_id: str, appid: Any) -> dict[str, Any]:
        app = self.store.get(app_id)
        if appid in (None, "", 0):
            app["steam_appid"] = None
        else:
            try:
                num = int(appid)
            except (TypeError, ValueError) as exc:
                raise FileError(400, "Invalid appid") from exc
            if isinstance(appid, bool) or not 0 < num < 2**32:
                raise FileError(400, "Invalid appid")
            app["steam_appid"] = num
        self.store.save()
        return {"ok": True, "app": self._public(app)}

    def active_job_for(self, app_id: str) -> str | None:
        job_id = self._busy.get(app_id)
        job = self.jobs.get(job_id) if job_id else None
        return job_id if job and job.get("status") in ACTIVE_STATUSES else None


# ----------------------------------------------------------------- routes


def _ok(data: Any, status: int = 200) -> web.StreamResponse:
    return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})


def _err(exc: FileError) -> web.StreamResponse:
    return web.json_response(exc.payload(), status=exc.status, headers={"Cache-Control": "no-store"})


async def _body(request: web.Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise FileError(400, "Invalid JSON body") from exc
    if not isinstance(data, dict):
        raise FileError(400, "JSON object expected")
    return data


def register_routes(app: web.Application, server: Any) -> None:
    """``/api/apps/*``. Auth and same-origin come from the server's middleware."""
    mgr: AppManager | None = getattr(server, "apps", None)
    if mgr is None:
        mgr = AppManager(server.files, server.jobs, server.downloads, server.settings.dir, logger=server.logger)
        server.apps = mgr

    def handler(fn: Callable[[web.Request], Any]) -> Callable[[web.Request], Any]:
        async def wrapped(request: web.Request) -> web.StreamResponse:
            try:
                return await fn(request)
            except FileError as exc:
                return _err(exc)

        return wrapped

    @handler
    async def list_apps(_request: web.Request) -> web.StreamResponse:
        return _ok(await asyncio.to_thread(mgr.list))

    @handler
    async def resolve(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        return _ok(await mgr.resolve(str(body.get("url", ""))))

    @handler
    async def install(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        job = await mgr.install(
            str(body.get("url", "")),
            asset_name=str(body.get("asset", "") or ""),
            name=str(body.get("name", "") or ""),
            root=str(body.get("root", "") or ""),
            rel=str(body.get("path", "") or ""),
        )
        return _ok({"job": job}, status=202)

    @handler
    async def check_updates(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        return _ok(await mgr.check_updates(str(body.get("id", "") or "")))

    @handler
    async def update(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        job = await mgr.update(str(body.get("id", "")), asset_name=str(body.get("asset", "") or ""))
        return _ok({"job": job}, status=202)

    @handler
    async def rollback(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        return _ok(await mgr.rollback(str(body.get("id", ""))))

    @handler
    async def adopt(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        return _ok(await mgr.adopt(
            str(body.get("root", "")),
            str(body.get("path", "")),
            name=str(body.get("name", "") or ""),
            source_url=str(body.get("source_url", "") or ""),
            force=body.get("force") is True,
        ))

    @handler
    async def remove(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        return _ok(await mgr.remove(str(body.get("id", "")), delete_files=body.get("delete_files") is True))

    @handler
    async def steam_appid(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        return _ok(mgr.set_steam_appid(request.match_info.get("app_id", ""), body.get("appid")))

    app.router.add_get("/api/apps/list", list_apps)
    app.router.add_post("/api/apps/resolve", resolve)
    app.router.add_post("/api/apps/install", install)
    app.router.add_post("/api/apps/check-updates", check_updates)
    app.router.add_post("/api/apps/update", update)
    app.router.add_post("/api/apps/rollback", rollback)
    app.router.add_post("/api/apps/adopt", adopt)
    app.router.add_post("/api/apps/remove", remove)
    app.router.add_post("/api/apps/{app_id}/steam-appid", steam_appid)
