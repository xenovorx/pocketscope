"""Root-jailed file operations and streamed uploads for PocketScope."""

from __future__ import annotations

import os
import pwd
import re
import secrets
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class FileRoot:
    """Configured or auto-discovered browsable root directory."""

    id: str
    label: str
    path: Path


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
    ) -> None:
        self.settings = settings
        self._explicit_roots = roots
        self.min_free_bytes = min_free_bytes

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
        for root in self.current_roots():
            try:
                usage = self.disk_usage(root.path)
            except OSError:
                usage = {"free_bytes": 0, "total_bytes": 0}
            out.append(
                {
                    "id": root.id,
                    "label": root.label,
                    "free_bytes": usage["free_bytes"],
                    "total_bytes": usage["total_bytes"],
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
        try:
            with os.scandir(target) as it:
                for entry in it:
                    if entry.name.startswith(".pocketscope-"):
                        continue  # PocketScope's own staging / partial downloads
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
        dest = src.parent / clean_new
        if dest.exists() or dest.is_symlink():
            raise FileError(409, f"Already exists: {clean_new}")
        try:
            os.rename(src, dest)
        except OSError as exc:
            raise FileError(500, f"Rename failed: {exc}") from exc
        parts = self.normalize_rel_path(rel_path)
        parts[-1] = clean_new
        return {"ok": True, "path": "/".join(parts)}

    def delete(self, root_id: str, rel_path: str) -> dict[str, Any]:
        """Delete a file, symlink, or directory inside root_id."""
        root_real, target = self.resolve_safe_path(root_id, rel_path, follow_final_symlink=False)
        if target == root_real:
            raise FileError(400, "Cannot delete root directory")
        if not (target.exists() or target.is_symlink()):
            raise FileError(404, "Path not found")
        try:
            if target.is_symlink() or not target.is_dir():
                os.unlink(target)
            else:
                shutil.rmtree(target)
        except OSError as exc:
            raise FileError(500, f"Delete failed: {exc}") from exc
        return {"ok": True}

    async def save_upload_part(self, target_dir: Path, filename: str, field: Any) -> dict[str, Any]:
        """Stream a multipart file field into a sibling .part file, then replace atomically."""
        clean = self.validate_name(os.path.basename(str(filename)))
        if not target_dir.is_dir():
            raise FileError(400, "Upload destination is not a directory")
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
