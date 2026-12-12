"""Root-jailed file operations and streamed uploads for PocketScope."""

from __future__ import annotations

import errno
import os
import pwd
import re
import secrets
import shutil
import stat as stat_mod
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from .auth import SettingsStore

ARCHIVE_SUFFIXES = (
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".tar.zst",
    ".tgz",
    ".txz",
    ".tbz2",
    ".tzst",
    ".zip",
    ".tar",
    ".7z",
    ".rar",
)

_SLUG_RE = re.compile(r"[^a-z0-9]+")


class FileError(Exception):
    """HTTP-mapped file operation error."""

    def __init__(self, status: int, message: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = dict(extra or {})

    def payload(self) -> dict[str, Any]:
        """JSON body for the HTTP error (``error`` + structured extras)."""
        return {"error": self.message, **self.extra}


PROTECTED_MESSAGE = "PocketScope protects this folder: Steam or Decky need it"
_TRASH_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_LIBRARY_PATH_RE = re.compile(r'"path"\s+"((?:[^"\\]|\\.)*)"')


def _real(path: str | os.PathLike[str]) -> str | None:
    try:
        return os.path.realpath(path)
    except OSError:
        return None


def _mount_points() -> list[str]:
    """Mount points from ``/proc/self/mounts`` (octal escapes decoded)."""
    out: list[str] = []
    try:
        with open("/proc/self/mounts", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                fields = line.split()
                if len(fields) >= 2:
                    out.append(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[1]))
    except OSError:
        pass
    return out


def steam_library_paths(steam_root: Path) -> list[Path]:
    """Library folders listed in Steam's ``libraryfolders.vdf`` (steamapps/,
    falling back to config/), always including ``steam_root`` itself."""
    libs: list[Path] = [steam_root]
    for vdf in (steam_root / "steamapps" / "libraryfolders.vdf", steam_root / "config" / "libraryfolders.vdf"):
        try:
            text = vdf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw in _LIBRARY_PATH_RE.findall(text):
            val = re.sub(r"\\(.)", r"\1", raw)
            if val:
                libs.append(Path(val))
        break
    return libs


def protected_paths(home: Path, extra_mounts: list[str] | None = None) -> set[str]:
    """Resolved real paths PocketScope never renames or deletes (nor any of
    their ancestors): Decky, Steam and its libraries, Flatpak, config, SSH and
    the Trash folders. Only paths that exist are returned. ``home`` is passed
    in so tests never read the real home's Steam files."""
    home = Path(home)
    uid = os.getuid()
    cands: list[Path] = [
        home / "homebrew",
        home / ".steam",
        home / ".var" / "app",
        home / ".local" / "share" / "flatpak",
        home / ".config",
        home / ".ssh",
        home / ".local" / "share" / "Trash",
    ]
    steam_roots: list[Path] = []
    for cand in (
        home / ".local" / "share" / "Steam",
        home / ".steam" / "steam",
        home / ".steam" / "root",
        home / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
    ):
        real = _real(cand)
        if real and os.path.isdir(real) and Path(real) not in steam_roots:
            steam_roots.append(Path(real))
    for steam in steam_roots:
        cands += [steam, steam / "userdata", steam / "config"]
        for lib in steam_library_paths(steam):
            cands += [lib / "steamapps", lib / "steamapps" / "common", lib / "steamapps" / "compatdata"]
    for mount in [*(extra_mounts or []), *_mount_points()]:
        cands += [Path(mount) / f".Trash-{uid}", Path(mount) / ".Trash"]
    out: set[str] = set()
    for cand in cands:
        if os.path.lexists(cand):
            real = _real(cand)
            if real:
                out.add(real)
    return out


def is_protected(real_path: str, protected: set[str]) -> bool:
    """True when ``real_path`` is a protected path or an ancestor of one."""
    if real_path in protected:
        return True
    prefix = real_path.rstrip("/") + "/"
    return any(p.startswith(prefix) for p in protected)


@dataclass(frozen=True)
class FileRoot:
    """Configured or auto-discovered browsable root directory."""

    id: str
    label: str
    path: Path


@dataclass(frozen=True)
class MovePlan:
    """A checked move: ``src`` (a link is moved as itself) into ``dest_dir``."""

    src: Path
    dest_dir: Path
    src_root: str
    src_rel: str
    dest_root: str
    dest_rel: str  # the destination folder, relative to dest_root
    is_dir: bool

    @property
    def dest(self) -> Path:
        return self.dest_dir / self.src.name

    @property
    def dest_item_rel(self) -> str:
        return "/".join(p for p in (self.dest_rel, self.src.name) if p)


def is_archive_name(name: str) -> bool:
    """Return True if filename matches a supported archive extension."""
    lower = name.lower()
    return any(lower.endswith(suffix) for suffix in ARCHIVE_SUFFIXES)


def _slugify(text: str) -> str:
    slug = _SLUG_RE.sub("-", text.lower()).strip("-")
    return slug or "root"


def _is_readable_dir(path: Path) -> bool:
    try:
        return path.is_dir() and os.access(path, os.R_OK | os.X_OK)
    except OSError:
        return False


def discover_roots(configured: list[dict[str, Any]] | None = None) -> list[FileRoot]:
    """Discover browsable roots: configured list or Home + mounted media."""
    roots: list[FileRoot] = []
    seen_real: set[str] = set()
    used_ids: set[str] = set()

    def add_root(root_id: str, label: str, candidate: Path) -> None:
        if not _is_readable_dir(candidate):
            return
        try:
            real = os.path.realpath(candidate)
        except OSError:
            return
        if real in seen_real:
            return
        seen_real.add(real)
        slug = _slugify(root_id)
        final_id = slug
        idx = 2
        while final_id in used_ids:
            final_id = f"{slug}-{idx}"
            idx += 1
        used_ids.add(final_id)
        roots.append(FileRoot(id=final_id, label=label, path=Path(real)))

    if configured:
        for item in configured:
            if not isinstance(item, dict):
                continue
            raw_path = str(item.get("path", "")).strip()
            if not raw_path:
                continue
            label = str(item.get("label") or Path(raw_path).name or raw_path)
            rid = str(item.get("id") or label)
            add_root(rid, label, Path(raw_path).expanduser())
        if roots:
            return roots

    add_root("home", "Home", Path.home())

    try:
        username = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        username = ""

    scan_bases: list[tuple[str, Path]] = []
    if username:
        scan_bases.append(("media", Path("/run/media") / username))
    scan_bases.append(("media", Path("/run/media")))
    scan_bases.append(("mnt", Path("/mnt")))

    for prefix, base in scan_bases:
        if not _is_readable_dir(base):
            continue
        try:
            children = sorted(base.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in children:
            if child.name == username and base == Path("/run/media"):
                continue
            add_root(f"{prefix}-{child.name}", child.name, child)

    return roots


class FileManager:
    """Safe root-jailed file browser, upload streamer, and file mutator."""

    def __init__(
        self,
        settings: SettingsStore | None = None,
        roots: list[FileRoot] | None = None,
        min_free_bytes: int = 256 * 1024 * 1024,
        home: Path | None = None,
    ) -> None:
        self.settings = settings
        self._explicit_roots = roots
        self.min_free_bytes = min_free_bytes
        # With explicit roots (tests, demo screenshots) the first root stands
        # in for home, so protected folders and the Trash never touch the
        # real home of the machine running the tests.
        self.home = Path(home) if home is not None else (Path(roots[0].path) if roots else Path.home())
        self.uid = os.getuid()
        self._trash_ids: OrderedDict[str, tuple[str, str, str]] = OrderedDict()
        # Hooks for tests (other filesystems are hard to fake otherwise).
        self._st_dev: Callable[[str], int] = lambda p: os.stat(p).st_dev
        self._ismount: Callable[[str], bool] = os.path.ismount
        self._rename: Callable[[Path, Path], None] = os.rename
        # Running moves to another drive: job id -> (source, destination item),
        # absolute paths. Nothing else may touch them until the job ends.
        self.moving: dict[str, tuple[str, str]] = {}

    @property
    def show_hidden(self) -> bool:
        return bool(self.settings and self.settings.data.get("show_hidden_files"))

    def protected(self) -> set[str]:
        """Real paths that may not be renamed or deleted (see ``protected_paths``)."""
        roots: list[str] = []
        for root in self.current_roots():
            real = _real(root.path)
            if real:
                roots.append(real)
        mounts = [m for m in _mount_points() if any(m == r or m.startswith(r.rstrip("/") + "/") for r in roots)]
        return protected_paths(self.home, extra_mounts=roots + mounts)

    def _check_not_protected(self, target: Path, protected: set[str] | None = None) -> None:
        if target.is_symlink():
            return  # removing or renaming a link never touches its target
        real = _real(target)
        if real and is_protected(real, protected if protected is not None else self.protected()):
            raise FileError(403, PROTECTED_MESSAGE)

    @staticmethod
    def _overlap(a: str, b: str) -> bool:
        return a == b or a.startswith(b.rstrip("/") + "/") or b.startswith(a.rstrip("/") + "/")

    def check_not_moving(self, *paths: str | os.PathLike[str]) -> None:
        """409 when a path is, contains or is inside an item a running move
        copies from or into (its original would be deleted, or the copy lost)."""
        for path in paths:
            p = str(path)
            for src, dest in self.moving.values():
                if self._overlap(p, src) or self._overlap(p, dest):
                    name = os.path.basename(src)
                    raise FileError(409, f"“{name}” is being moved right now: wait until that job is done")

    def check_not_moving_into(self, folder: str | os.PathLike[str]) -> None:
        """409 when new files in ``folder`` would land inside a running move."""
        f = str(folder)
        for src, dest in self.moving.values():
            for busy in (src, dest):
                if f == busy or f.startswith(busy.rstrip("/") + "/"):
                    name = os.path.basename(src)
                    raise FileError(409, f"“{name}” is being moved right now: wait until that job is done")

    def current_roots(self) -> list[FileRoot]:
        if self._explicit_roots is not None:
            return list(self._explicit_roots)
        configured = self.settings.data.get("roots") if self.settings else None
        return discover_roots(configured if isinstance(configured, list) else None)

    def _find_root(self, root_id: str) -> FileRoot:
        roots = self.current_roots()
        if not root_id and roots:
            return roots[0]
        for root in roots:
            if root.id == root_id:
                return root
        raise FileError(404, f"Unknown root: {root_id}")

    def locate(self, path: str | os.PathLike[str]) -> tuple[str, str] | None:
        """``(root_id, rel_path)`` of an absolute path inside a root (the
        deepest matching root), or None."""
        try:
            real = os.path.realpath(path)
        except OSError:
            return None
        best: tuple[str, str, str] | None = None
        for root in self.current_roots():
            try:
                root_real = os.path.realpath(root.path)
            except OSError:
                continue
            if os.path.commonpath([root_real, real]) != root_real:
                continue
            if best is None or len(root_real) > len(best[2]):
                rel = os.path.relpath(real, root_real)
                best = (root.id, "" if rel == "." else rel, root_real)
        return (best[0], best[1]) if best else None

    @staticmethod
    def validate_name(name: str) -> str:
        """Validate a single filename or folder name segment."""
        clean = str(name)
        if not clean or clean in {".", ".."} or "/" in clean or "\\" in clean or "\x00" in clean:
            raise FileError(400, "Invalid file or folder name")
        return clean

    @staticmethod
    def normalize_rel_path(rel_path: str) -> list[str]:
        """Split and validate a relative path into clean segments."""
        raw = str(rel_path or "")
        if "\x00" in raw or "\\" in raw:
            raise FileError(400, "Invalid path")
        parts = [seg for seg in raw.split("/") if seg != ""]
        for seg in parts:
            if seg in {".", ".."}:
                raise FileError(403, "Path traversal is not allowed")
        return parts

    def resolve_safe_path(
        self,
        root_id: str,
        rel_path: str = "",
        *,
        allow_missing_leaf: bool = False,
        follow_final_symlink: bool = True,
    ) -> tuple[Path, Path]:
        """Resolve a path inside root_id, blocking traversal and symlink escapes."""
        root = self._find_root(root_id)
        try:
            root_real = Path(os.path.realpath(root.path))
        except OSError as exc:
            raise FileError(404, f"Root unavailable: {exc}") from exc

        parts = self.normalize_rel_path(rel_path)
        if not parts:
            if allow_missing_leaf or not follow_final_symlink:
                raise FileError(400, "Operation requires a file or subfolder path")
            return root_real, root_real

        if allow_missing_leaf or not follow_final_symlink:
            parent_candidate = root_real.joinpath(*parts[:-1]) if len(parts) > 1 else root_real
            try:
                parent_real = Path(os.path.realpath(parent_candidate))
            except OSError as exc:
                raise FileError(404, f"Parent path unavailable: {exc}") from exc
            if os.path.commonpath([str(root_real), str(parent_real)]) != str(root_real):
                raise FileError(403, "Path escapes root")
            leaf = self.validate_name(parts[-1])
            candidate = parent_real / leaf
            if follow_final_symlink and (candidate.exists() or candidate.is_symlink()):
                leaf_real = Path(os.path.realpath(candidate))
                if os.path.commonpath([str(root_real), str(leaf_real)]) != str(root_real):
                    raise FileError(403, "Symlink escapes root")
                return root_real, leaf_real
            return root_real, candidate

        candidate = root_real.joinpath(*parts)
        try:
            target_real = Path(os.path.realpath(candidate))
        except OSError as exc:
            raise FileError(404, f"Path unavailable: {exc}") from exc
        if os.path.commonpath([str(root_real), str(target_real)]) != str(root_real):
            raise FileError(403, "Path escapes root")
        return root_real, target_real

    @staticmethod
    def disk_usage(path: Path) -> dict[str, int]:
        """Return free and total bytes on the filesystem containing path."""
        st = os.statvfs(path)
        return {
            "free_bytes": int(st.f_bavail * st.f_frsize),
            "total_bytes": int(st.f_blocks * st.f_frsize),
        }

    def check_free_space(self, target_dir: Path, needed_bytes: int = 0) -> None:
        """Ensure target_dir keeps at least min_free_bytes headroom."""
        try:
            free = self.disk_usage(target_dir)["free_bytes"]
        except OSError as exc:
            raise FileError(500, f"Cannot inspect disk space: {exc}") from exc
        if free - max(0, int(needed_bytes)) < self.min_free_bytes:
            raise FileError(507, "Insufficient free disk space")

    def get_roots(self) -> list[dict[str, Any]]:
        """Serialize browsable roots with disk usage info."""
        out: list[dict[str, Any]] = []
        home_real = _real(self.home)
        for root in self.current_roots():
            try:
                usage = self.disk_usage(root.path)
            except OSError:
                usage = {"free_bytes": 0, "total_bytes": 0}
            root_real = _real(root.path)
            is_home = bool(
                root_real
                and (
                    root_real == "/"
                    or (home_real and os.path.commonpath([root_real, home_real]) == root_real)
                )
            )
            out.append(
                {
                    "id": root.id,
                    "label": root.label,
                    "free_bytes": usage["free_bytes"],
                    "total_bytes": usage["total_bytes"],
                    "is_home": is_home,
                }
            )
        return out

    def list_dir(self, root_id: str, rel_path: str = "") -> dict[str, Any]:
        """List directory contents inside root_id."""
        roots = self.get_roots()
        effective_root = root_id or (roots[0]["id"] if roots else "")
        parts = self.normalize_rel_path(rel_path)
        _, target = self.resolve_safe_path(effective_root, rel_path)
        if not target.exists():
            raise FileError(404, "Directory not found")
        if not target.is_dir():
            raise FileError(400, "Path is not a directory")

        entries: list[dict[str, Any]] = []
        show_hidden = self.show_hidden
        protected = self.protected()
        try:
            with os.scandir(target) as it:
                for entry in it:
                    if entry.name.startswith(".pocketscope-"):
                        continue  # PocketScope's own staging / partial downloads
                    if entry.name.startswith(".") and not show_hidden:
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                        is_link = entry.is_symlink()
                        if is_link:
                            try:
                                target_st = entry.stat(follow_symlinks=True)
                                is_dir = os.path.isdir(entry.path)
                                size = 0 if is_dir else int(target_st.st_size)
                                mtime = int(target_st.st_mtime)
                            except OSError:
                                is_dir = False
                                size = 0
                                mtime = int(st.st_mtime)
                        else:
                            is_dir = entry.is_dir(follow_symlinks=False)
                            size = 0 if is_dir else int(st.st_size)
                            mtime = int(st.st_mtime)
                    except OSError:
                        continue

                    entries.append(
                        {
                            "name": entry.name,
                            "is_dir": is_dir,
                            "is_symlink": is_link,
                            "is_archive": (not is_dir) and is_archive_name(entry.name),
                            "is_torrent": (not is_dir) and entry.name.lower().endswith(".torrent"),
                            "size": size,
                            "mtime": mtime,
                            "protected": (not is_link)
                            and is_protected(os.path.join(str(target), entry.name), protected),
                        }
                    )
        except OSError as exc:
            raise FileError(403, f"Cannot read directory: {exc}") from exc

        entries.sort(key=lambda item: (0 if item["is_dir"] else 1, item["name"].lower()))
        norm_rel = "/".join(parts)
        return {
            "root": effective_root,
            "path": norm_rel,
            "roots": roots,
            "disk": self.disk_usage(target),
            "entries": entries,
        }

    def mkdir(self, root_id: str, rel_path: str, name: str) -> dict[str, Any]:
        """Create a new directory inside root_id/rel_path."""
        clean_name = self.validate_name(name)
        _, parent = self.resolve_safe_path(root_id, rel_path)
        if not parent.is_dir():
            raise FileError(400, "Target parent is not a directory")
        dest = parent / clean_name
        if dest.exists() or dest.is_symlink():
            raise FileError(409, f"Already exists: {clean_name}")
        self.check_not_moving(dest)
        try:
            dest.mkdir(parents=False, exist_ok=False)
        except OSError as exc:
            raise FileError(500, f"Failed to create folder: {exc}") from exc
        norm_rel = "/".join(self.normalize_rel_path(rel_path) + [clean_name])
        return {"ok": True, "path": norm_rel}

    def rename(self, root_id: str, rel_path: str, new_name: str) -> dict[str, Any]:
        """Rename a file or directory within the same parent folder."""
        clean_new = self.validate_name(new_name)
        root_real, src = self.resolve_safe_path(root_id, rel_path, follow_final_symlink=False)
        if src == root_real:
            raise FileError(400, "Cannot rename root directory")
        if not (src.exists() or src.is_symlink()):
            raise FileError(404, "Source path not found")
        self._check_not_protected(src)
        dest = src.parent / clean_new
        if dest.exists() or dest.is_symlink():
            raise FileError(409, f"Already exists: {clean_new}")
        self.check_not_moving(src, dest)
        try:
            os.rename(src, dest)
        except OSError as exc:
            raise FileError(500, f"Rename failed: {exc}") from exc
        parts = self.normalize_rel_path(rel_path)
        parts[-1] = clean_new
        return {"ok": True, "path": "/".join(parts)}

    def root_label(self, root_id: str) -> str:
        for root in self.current_roots():
            if root.id == root_id:
                return root.label
        return root_id

    def plan_move(self, root_id: str, rel_path: str, dest_root_id: str, dest_rel: str) -> MovePlan:
        """Check a move of root_id/rel_path into the folder dest_root_id/dest_rel
        (same rules as Rename: protected items stay, nothing is overwritten)."""
        _, src = self.resolve_safe_path(root_id, rel_path, follow_final_symlink=False)
        if not (src.exists() or src.is_symlink()):
            raise FileError(404, "Source path not found")
        if src.name.startswith(".pocketscope-"):
            raise FileError(400, "PocketScope is using this item")
        self._check_not_protected(src)
        if not os.access(src.parent, os.W_OK | os.X_OK):
            raise FileError(403, "PocketScope can't remove things from this folder, so it can't move them out")
        is_dir = src.is_dir() and not src.is_symlink()
        if is_dir:
            try:
                other_drive = os.lstat(src).st_dev != os.lstat(src.parent).st_dev or os.path.ismount(src)
            except OSError as exc:
                raise FileError(500, f"Cannot inspect “{src.name}”: {exc.strerror or exc}") from exc
            if other_drive:
                raise FileError(400, "This is a drive or volume of its own (a mount point): it can't be moved")
        _, dest_dir = self.resolve_safe_path(dest_root_id, dest_rel)
        if not dest_dir.exists():
            raise FileError(404, "The destination folder is gone")
        if not dest_dir.is_dir():
            raise FileError(400, "The destination is not a folder")
        if not os.access(dest_dir, os.W_OK | os.X_OK):
            raise FileError(403, "PocketScope can't write to that folder")
        if str(dest_dir) == (_real(src.parent) or str(src.parent)):
            raise FileError(400, "It is already in that folder")
        if is_dir:
            src_real = _real(src) or str(src)
            if str(dest_dir) == src_real or str(dest_dir).startswith(src_real.rstrip("/") + "/"):
                raise FileError(400, "A folder can't be moved into itself")
        if os.path.lexists(dest_dir / src.name):
            raise FileError(409, f"“{src.name}” already exists in that folder")
        self.check_not_moving(src, dest_dir / src.name)
        return MovePlan(
            src=src,
            dest_dir=dest_dir,
            src_root=self._find_root(root_id).id,
            src_rel="/".join(self.normalize_rel_path(rel_path)),
            dest_root=self._find_root(dest_root_id).id,
            dest_rel="/".join(self.normalize_rel_path(dest_rel)),
            is_dir=is_dir,
        )

    def move(self, plan: MovePlan) -> dict[str, Any] | None:
        """Move on one drive (instant). None when the destination is on
        another drive: that needs a copy (``MoveJobManager``)."""
        try:
            self._rename(plan.src, plan.dest)
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                return None
            raise FileError(500, f"Move failed: {exc.strerror or exc}") from exc
        return {"ok": True, "root": plan.dest_root, "path": plan.dest_item_rel, "folder": plan.dest_rel}

    def delete(self, root_id: str, rel_path: str, permanent: bool = False) -> dict[str, Any]:
        """Delete a file, symlink, or directory inside root_id: into the Trash
        unless ``permanent`` (then gone for good)."""
        root_real, target = self.resolve_safe_path(root_id, rel_path, follow_final_symlink=False)
        if target == root_real:
            raise FileError(400, "Cannot delete root directory")
        if not (target.exists() or target.is_symlink()):
            raise FileError(404, "Path not found")
        self._check_not_protected(target)
        self.check_not_moving(target)
        if not permanent:
            return self.trash(target)
        try:
            if target.is_symlink() or not target.is_dir():
                os.unlink(target)
            else:
                shutil.rmtree(target)
        except OSError as exc:
            raise FileError(500, f"Delete failed: {exc}") from exc
        return {"ok": True}

    # ------------------------------------------------------------- trash
    # freedesktop.org Trash spec: the home trash for the home filesystem,
    # ``<mount>/.Trash-<uid>`` on other filesystems, so Desktop Mode's file
    # manager shows (and can restore) what PocketScope trashed.

    def _home_trash(self) -> Path:
        return self.home / ".local" / "share" / "Trash"

    def _mount_of(self, path: str) -> str:
        cur = path
        while not self._ismount(cur):
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        return cur

    def _trash_dirs(self) -> list[tuple[Path, str | None]]:
        """Every trash PocketScope can see: (trash dir, mount point or None
        for the home trash)."""
        out: list[tuple[Path, str | None]] = [(self._home_trash(), None)]
        seen = {_real(self._home_trash())}
        mounts: set[str] = set()
        for root in self.current_roots():
            real = _real(root.path)
            if not real:
                continue
            mounts.add(self._mount_of(real))
            for m in _mount_points():
                if m.startswith(real.rstrip("/") + "/"):
                    mounts.add(m)
        for mount in sorted(mounts):
            cand = Path(mount) / f".Trash-{self.uid}"
            real = _real(cand)
            if real in seen or not cand.is_dir() or cand.is_symlink():
                continue
            seen.add(real)
            out.append((cand, mount))
        return out

    def _in_trash(self, real_parent: str) -> bool:
        for trash, _ in self._trash_dirs():
            t = _real(trash)
            if t and (real_parent == t or real_parent.startswith(t.rstrip("/") + "/")):
                return True
        parts = Path(real_parent).parts
        return any(p == ".Trash" or p.startswith(".Trash-") for p in parts)

    def _trash_for(self, target: Path) -> tuple[Path, str | None]:
        """The trash folder for ``target`` (created if needed)."""
        parent_real = _real(target.parent) or str(target.parent)
        try:
            same_fs = self._st_dev(parent_real) == self._st_dev(str(self.home))
        except OSError as exc:
            raise FileError(500, f"Cannot inspect the drive: {exc}") from exc
        no_trash = {"can_trash": False}
        if same_fs:
            trash, mount = self._home_trash(), None
            try:
                for sub in ("files", "info"):
                    (trash / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
            except OSError as exc:
                raise FileError(409, f"No trash folder here ({exc.strerror}): delete permanently instead", no_trash) from exc
            return trash, mount
        mount = self._mount_of(parent_real)
        trash = Path(mount) / f".Trash-{self.uid}"
        try:
            if trash.is_symlink() or (trash.exists() and not trash.is_dir()):
                raise FileError(409, "This drive's trash folder is not usable: delete permanently instead", no_trash)
            if not trash.exists():
                os.mkdir(trash, 0o700)
                try:
                    os.chmod(trash, 0o700)
                except OSError:
                    pass  # FAT32 / exFAT SD cards: no Unix modes (EPERM / ENOTSUP)
            elif os.stat(trash).st_uid != self.uid:
                raise FileError(409, "This drive's trash folder belongs to someone else: delete permanently instead", no_trash)
            for sub in ("files", "info"):
                p = trash / sub
                if not p.is_dir():
                    os.mkdir(p, 0o700)
            if not os.access(trash / "files", os.W_OK) or not os.access(trash / "info", os.W_OK):
                raise PermissionError(13, "Permission denied")
        except FileError:
            raise
        except OSError as exc:
            raise FileError(
                409, f"This drive can't hold a trash folder ({exc.strerror}): delete permanently instead", no_trash
            ) from exc
        return trash, mount

    def trash(self, target: Path) -> dict[str, Any]:
        """Move ``target`` (not followed if it is a link) into the trash."""
        parent_real = _real(target.parent) or str(target.parent)
        if self._in_trash(parent_real):
            raise FileError(400, "This is already in the trash: delete it permanently instead")
        trash, mount = self._trash_for(target)
        orig = os.path.join(parent_real, target.name)
        rec = os.path.relpath(orig, mount) if mount else orig
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        body = f"[Trash Info]\nPath={quote(rec, safe='/')}\nDeletionDate={stamp}\n".encode()
        files_dir, info_dir = trash / "files", trash / "info"
        name = ""
        for i in range(1, 1000):
            cand = target.name if i == 1 else f"{target.name}.{i}"
            info_path = info_dir / f"{cand}.trashinfo"
            try:
                fd = os.open(info_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            except OSError as exc:
                raise FileError(409, f"Cannot write to the trash ({exc.strerror}): delete permanently instead",
                                {"can_trash": False}) from exc
            if os.path.lexists(files_dir / cand):
                os.close(fd)
                os.unlink(info_path)
                continue
            try:
                os.write(fd, body)
            finally:
                os.close(fd)
            name = cand
            break
        if not name:
            raise FileError(409, "Too many items with this name in the trash")
        try:
            os.rename(target, files_dir / name)
        except OSError as exc:
            try:
                os.unlink(info_dir / f"{name}.trashinfo")
            except OSError:
                pass
            raise FileError(500, f"Move to trash failed: {exc.strerror}") from exc
        trash_id = secrets.token_urlsafe(12)
        self._trash_ids[trash_id] = (str(trash), name, orig)
        while len(self._trash_ids) > 500:
            self._trash_ids.popitem(last=False)
        return {"ok": True, "trash_id": trash_id, "name": target.name}

    def restore(self, trash_id: str) -> dict[str, Any]:
        """Move a just-trashed item back (the id is opaque and server-side)."""
        tid = str(trash_id or "")
        if not _TRASH_ID_RE.match(tid):
            raise FileError(400, "Invalid trash id")
        entry = self._trash_ids.get(tid)
        if entry is None:
            raise FileError(404, "Nothing to undo (too old, or already restored)")
        trash, name, orig = entry
        src = Path(trash) / "files" / name
        dest = Path(orig)
        if not os.path.lexists(src):
            self._trash_ids.pop(tid, None)
            raise FileError(404, "It is no longer in the trash")
        where = self.locate(dest.parent)
        if where is None:
            raise FileError(403, "The original folder is outside PocketScope's folders")
        parent_real = _real(dest.parent)
        if not parent_real or not os.path.isdir(parent_real):
            raise FileError(409, "The original folder is gone")
        dest = Path(parent_real) / dest.name
        if dest.exists() or dest.is_symlink():
            raise FileError(409, f"Already exists: {dest.name}")
        try:
            os.rename(src, dest)
        except OSError as exc:
            raise FileError(500, f"Restore failed: {exc.strerror}") from exc
        try:
            os.unlink(Path(trash) / "info" / f"{name}.trashinfo")
        except OSError:
            pass
        self._trash_ids.pop(tid, None)
        root_id, rel_parent = where
        return {"ok": True, "root": root_id, "path": "/".join(p for p in (rel_parent, dest.name) if p)}

    @staticmethod
    def _tree_size(path: Path) -> int:
        """Bytes under ``path`` without following any symlink."""
        total = 0
        stack = [str(path)]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if stat_mod.S_ISDIR(st.st_mode):
                            stack.append(entry.path)
                        else:
                            total += int(st.st_blocks) * 512 if st.st_blocks else int(st.st_size)
            except OSError:
                continue
        return total

    def trash_info(self) -> dict[str, Any]:
        """Size and item count of every visible trash (blocking: run in a thread)."""
        size = 0
        items = 0
        for trash, _ in self._trash_dirs():
            files = trash / "files"
            if not files.is_dir():
                continue
            size += self._tree_size(files)
            try:
                items += sum(1 for _ in os.scandir(files))
            except OSError:
                pass
        return {"size": size, "items": items}

    def empty_trash(self) -> dict[str, Any]:
        """Permanently delete everything in every visible trash (blocking)."""
        removed = 0
        errors = 0
        for trash, _ in self._trash_dirs():
            for sub in ("files", "info"):
                d = trash / sub
                if not d.is_dir() or d.is_symlink():
                    continue
                try:
                    entries = list(os.scandir(d))
                except OSError:
                    errors += 1
                    continue
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            shutil.rmtree(entry.path)
                        else:
                            os.unlink(entry.path)
                        if sub == "files":
                            removed += 1
                    except OSError:
                        errors += 1
            # A spec-aware file manager's size cache; stale once emptied.
            try:
                os.unlink(trash / "directorysizes")
            except OSError:
                pass
        self._trash_ids.clear()
        return {"ok": True, "removed": removed, "errors": errors}

    async def save_upload_part(self, target_dir: Path, filename: str, field: Any) -> dict[str, Any]:
        """Stream a multipart file field into a sibling .part file, then replace atomically."""
        clean = self.validate_name(os.path.basename(str(filename)))
        if not target_dir.is_dir():
            raise FileError(400, "Upload destination is not a directory")
        self.check_not_moving(target_dir / clean)
        self.check_free_space(target_dir)

        part_name = f".{clean}.{secrets.token_hex(4)}.pocketscope.part"
        part_path = target_dir / part_name
        dest_path = target_dir / clean
        written = 0
        next_check = 4 * 1024 * 1024

        fd = os.open(part_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        fh = os.fdopen(fd, "wb")
        try:
            while True:
                chunk = await field.read_chunk(65536)
                if not chunk:
                    break
                written += len(chunk)
                if written >= next_check:
                    self.check_free_space(target_dir)
                    next_check += 4 * 1024 * 1024
                fh.write(chunk)
            fh.flush()
            os.fsync(fh.fileno())
            fh.close()
            os.replace(part_path, dest_path)
            return {"name": clean, "size": written}
        except BaseException:
            try:
                fh.close()
            except Exception:
                pass
            try:
                if part_path.exists():
                    os.unlink(part_path)
            except OSError:
                pass
            raise
