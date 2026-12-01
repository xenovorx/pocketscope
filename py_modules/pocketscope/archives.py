"""Safe archive pre-inspection, staging extraction, and job tracking."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Awaitable, Callable

from .files import FileError, FileManager

_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_TAR_SUFFIXES = (
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".tar.zst",
    ".tgz",
    ".txz",
    ".tbz2",
    ".tzst",
    ".tar",
)


def archive_kind(name: str) -> str | None:
    """Return archive kind string or None if unsupported."""
    lower = name.lower()
    if lower.endswith(".zip"):
        return "zip"
    if lower.endswith((".tar.zst", ".tzst")):
        return "tar_zst"
    if any(lower.endswith(ext) for ext in _TAR_SUFFIXES):
        return "tar"
    if lower.endswith(".7z"):
        return "7z"
    if lower.endswith(".rar"):
        return "rar"
    return None


def archive_stem(name: str) -> str:
    """Strip compound archive suffixes cleanly for 'extract into folder'."""
    lower = name.lower()
    for ext in _TAR_SUFFIXES:
        if lower.endswith(ext):
            stem = name[: -len(ext)]
            return stem or "extracted"
    stem = Path(name).stem
    return stem or "extracted"


def validate_member_path(member: str) -> PurePosixPath:
    """Validate an archive member path, blocking absolute paths and '..' traversal."""
    if not member or "\x00" in member:
        raise FileError(400, "Archive contains an empty or invalid path")
    norm = member.replace("\\", "/")
    if norm.startswith("/") or _DRIVE_RE.match(norm):
        raise FileError(400, f"Archive contains absolute path: {member}")
    parts = [p for p in norm.split("/") if p not in {"", "."}]
    if not parts:
        return PurePosixPath(".")
    for seg in parts:
        if seg == "..":
            raise FileError(400, f"Archive contains path traversal: {member}")
    return PurePosixPath(*parts)


def verify_staging_tree(staging: Path) -> None:
    """Verify extracted staging tree contains no special files or escaping symlinks."""
    staging_real = Path(os.path.realpath(staging))
    for root, dirs, files in os.walk(staging_real, followlinks=False):
        root_path = Path(root)
        for name in dirs + files:
            p = root_path / name
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                resolved = Path(os.path.realpath(p))
                if os.path.commonpath([str(staging_real), str(resolved)]) != str(staging_real):
                    raise FileError(400, f"Archive symlink escapes target directory: {name}")
            elif not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                raise FileError(400, f"Archive contains unsupported special file: {name}")


def _unique_folder(parent: Path, stem: str) -> Path:
    candidate = parent / stem
    idx = 2
    while candidate.exists() or candidate.is_symlink():
        candidate = parent / f"{stem} ({idx})"
        idx += 1
    return candidate


def _merge_move(src: Path, dst: Path) -> None:
    """Move src into dst, merging directories if dst already exists as a directory."""
    if not (dst.exists() or dst.is_symlink()):
        os.replace(src, dst)
        return
    if src.is_dir() and not src.is_symlink() and dst.is_dir() and not dst.is_symlink():
        for child in list(src.iterdir()):
            _merge_move(child, dst / child.name)
        src.rmdir()
        return
    if dst.is_dir() and not dst.is_symlink():
        shutil.rmtree(dst)
    os.replace(src, dst)


def _find_extractor(kind: str) -> tuple[str, str]:
    """Return (tool_kind, executable_path) for external archive formats."""
    if kind == "7z":
        p7z = shutil.which("7z")
        if p7z:
            return ("7z", p7z)
        bsd = shutil.which("bsdtar")
        if bsd:
            return ("bsdtar", bsd)
        raise FileError(501, "No extractor installed for .7z archives (install 7z or bsdtar)")
    if kind == "rar":
        unrar = shutil.which("unrar")
        if unrar:
            return ("unrar", unrar)
        bsd = shutil.which("bsdtar")
        if bsd:
            return ("bsdtar", bsd)
        raise FileError(501, "No extractor installed for .rar archives (install unrar or bsdtar)")
    if kind == "tar_zst":
        bsd = shutil.which("bsdtar")
        if bsd:
            return ("bsdtar", bsd)
        gtar = shutil.which("tar")
        if gtar:
            return ("tar_zst", gtar)
        raise FileError(501, "No extractor installed for .tar.zst archives (install bsdtar or tar)")
    raise FileError(400, f"Unsupported archive kind: {kind}")


def _inspect_7z_cli(exe: str, archive_path: Path) -> tuple[int, int]:
    proc = subprocess.run(
        [exe, "l", "-slt", "-ba", "--", str(archive_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise FileError(400, f"Failed to inspect 7z archive: {proc.stderr.strip() or proc.stdout.strip()}")
    total_size = 0
    file_count = 0
    cur_path = ""
    cur_size = 0
    cur_attr = ""
    cur_sym = ""

    def flush() -> None:
        nonlocal total_size, file_count
        if not cur_path:
            return
        if cur_sym or cur_attr.startswith("L"):
            raise FileError(400, f"Archive contains symlink: {cur_path}")
        rel = validate_member_path(cur_path)
        if str(rel) != ".":
            file_count += 1
            total_size += max(0, cur_size)

    for line in proc.stdout.splitlines():
        if not line.strip():
            flush()
            cur_path = ""
            cur_size = 0
            cur_attr = ""
            cur_sym = ""
            continue
        if " = " not in line:
            continue
        k, v = line.split(" = ", 1)
        if k == "Path":
            cur_path = v
        elif k == "Size" and v.isdigit():
            cur_size = int(v)
        elif k == "Attributes":
            cur_attr = v
        elif k == "Symbolic Link" and v:
            cur_sym = v
    flush()
    return file_count, total_size


def _inspect_bsdtar(exe: str, archive_path: Path) -> tuple[int, int]:
    proc = subprocess.run(
        [exe, "-tvf", str(archive_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise FileError(400, f"Failed to inspect archive: {proc.stderr.strip() or proc.stdout.strip()}")
    file_count = 0
    total_size = 0
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        if line[0] in {"l", "h", "c", "b", "p"}:
            raise FileError(400, "Archive contains unsupported link or special file")
        parts = line.split(None, 8)
        if len(parts) < 9:
            continue
        size_str = parts[4]
        name = parts[8]
        rel = validate_member_path(name)
        if str(rel) != ".":
            file_count += 1
            if size_str.isdigit():
                total_size += int(size_str)
    return file_count, total_size


def _inspect_tar_zst_cli(exe: str, archive_path: Path) -> tuple[int, int]:
    proc = subprocess.run(
        [exe, "--zstd", "-tvf", str(archive_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise FileError(400, f"Failed to inspect .tar.zst archive: {proc.stderr.strip()}")
    count = 0
    total = 0
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        if line[0] in {"l", "h", "c", "b", "p"}:
            raise FileError(400, "Archive contains unsupported link or special file")
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        if parts[2].isdigit():
            total += int(parts[2])
        rel = validate_member_path(parts[5])
        if str(rel) != ".":
            count += 1
    return count, total


def _inspect_unrar(exe: str, archive_path: Path) -> tuple[int, int]:
    proc = subprocess.run(
        [exe, "lb", str(archive_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise FileError(400, f"Failed to inspect .rar archive: {proc.stderr.strip() or proc.stdout.strip()}")
    count = 0
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        rel = validate_member_path(line.strip())
        if str(rel) != ".":
            count += 1
    return count, 0


def _extract_zip(
    archive_path: Path,
    staging: Path,
    file_manager: FileManager,
    dest_parent: Path,
    progress_cb: Callable[[int, int], None],
) -> None:
    try:
        zf = zipfile.ZipFile(archive_path, "r")
    except zipfile.BadZipFile as exc:
        raise FileError(400, f"Invalid zip archive: {exc}") from exc

    with zf:
        infos = zf.infolist()
        total_size = 0
        validated: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
        for info in infos:
            mode_type = (info.external_attr >> 16) & 0o170000
            if mode_type == 0o120000:
                raise FileError(400, f"Archive contains symlink: {info.filename}")
            rel = validate_member_path(info.filename)
            if str(rel) == ".":
                continue
            total_size += max(0, info.file_size)
            validated.append((info, rel))

        file_manager.check_free_space(dest_parent, total_size)
        total_files = len(validated)
        progress_cb(0, total_files)

        for idx, (info, rel) in enumerate(validated, start=1):
            target = staging.joinpath(*rel.parts)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    while True:
                        buf = src.read(65536)
                        if not buf:
                            break
                        dst.write(buf)
            progress_cb(idx, total_files)


def _extract_tar(
    archive_path: Path,
    staging: Path,
    file_manager: FileManager,
    dest_parent: Path,
    progress_cb: Callable[[int, int], None],
) -> None:
    try:
        tf = tarfile.open(archive_path, "r:*")
    except tarfile.TarError as exc:
        raise FileError(400, f"Invalid tar archive: {exc}") from exc

    with tf:
        members = tf.getmembers()
        total_size = 0
        validated: list[tarfile.TarInfo] = []
        for member in members:
            if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                raise FileError(400, f"Archive contains unsupported special file: {member.name}")
            if member.issym() or member.islnk():
                raise FileError(400, f"Archive contains symlink or hardlink: {member.name}")
            rel = validate_member_path(member.name)
            if str(rel) == ".":
                continue
            total_size += max(0, member.size)
            validated.append(member)

        file_manager.check_free_space(dest_parent, total_size)
        total_files = len(validated)
        progress_cb(0, total_files)

        for idx, member in enumerate(validated, start=1):
            try:
                tf.extract(member, path=staging, filter="data")
            except tarfile.FilterError as exc:
                raise FileError(400, f"Unsafe tar member blocked: {exc}") from exc
            progress_cb(idx, total_files)


def _extract_external(
    kind: str,
    archive_path: Path,
    staging: Path,
    file_manager: FileManager,
    dest_parent: Path,
    progress_cb: Callable[[int, int], None],
) -> None:
    tool, exe = _find_extractor(kind)
    if tool == "7z":
        total_files, total_size = _inspect_7z_cli(exe, archive_path)
        cmd = [exe, "x", "-y", "-bb0", f"-o{staging}", "--", str(archive_path)]
    elif tool == "bsdtar":
        total_files, total_size = _inspect_bsdtar(exe, archive_path)
        cmd = [exe, "-xf", str(archive_path), "-C", str(staging)]
    elif tool == "unrar":
        total_files, total_size = _inspect_unrar(exe, archive_path)
        cmd = [exe, "x", "-o+", "-y", str(archive_path), f"{staging}/"]
    else:
        total_files, total_size = _inspect_tar_zst_cli(exe, archive_path)
        cmd = [exe, "--zstd", "-xf", str(archive_path), "-C", str(staging)]

    file_manager.check_free_space(dest_parent, total_size)
    progress_cb(0, max(1, total_files))
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
    if proc.returncode != 0:
        raise FileError(500, f"Extraction failed: {proc.stderr.strip() or proc.stdout.strip()}")
    progress_cb(max(1, total_files), max(1, total_files))


def extract_archive_sync(
    file_manager: FileManager,
    archive_path: Path,
    dest_parent: Path,
    mode: str,
    progress_cb: Callable[[int, int], None],
) -> str:
    """Safely pre-inspect, extract to a staging dir, verify tree, and place into dest_parent."""
    kind = archive_kind(archive_path.name)
    if kind is None:
        raise FileError(400, f"Unsupported archive format: {archive_path.name}")

    if mode not in {"here", "folder"}:
        raise FileError(400, "Invalid extraction mode (expected 'here' or 'folder')")

    staging = Path(tempfile.mkdtemp(prefix=".pocketscope-extract-", dir=str(dest_parent)))
    try:
        if kind == "zip":
            _extract_zip(archive_path, staging, file_manager, dest_parent, progress_cb)
        elif kind == "tar":
            _extract_tar(archive_path, staging, file_manager, dest_parent, progress_cb)
        elif kind == "tar_zst":
            try:
                _extract_tar(archive_path, staging, file_manager, dest_parent, progress_cb)
            except FileError:
                _extract_external("tar_zst", archive_path, staging, file_manager, dest_parent, progress_cb)
        else:
            _extract_external(kind, archive_path, staging, file_manager, dest_parent, progress_cb)

        verify_staging_tree(staging)

        if mode == "folder":
            target_dir = _unique_folder(dest_parent, archive_stem(archive_path.name))
            os.replace(staging, target_dir)
            return target_dir.name

        for child in list(staging.iterdir()):
            _merge_move(child, dest_parent / child.name)
        return dest_parent.name
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


class ArchiveJobManager:
    """Tracks asynchronous archive extraction jobs and emits progress updates."""

    def __init__(self, file_manager: FileManager) -> None:
        self.file_manager = file_manager
        self._jobs: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def _prune_old(self) -> None:
        finished = [
            jid
            for jid, j in self._jobs.items()
            if j["status"] in {"done", "error", "cancelled"}
        ]
        while len(finished) > 50:
            oldest = finished.pop(0)
            self._jobs.pop(oldest, None)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        job = self._jobs.get(job_id)
        return dict(job) if job else None

    async def start_extract(
        self,
        root_id: str,
        rel_path: str,
        mode: str = "folder",
        on_update: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Validate archive + tool availability, then start extraction task."""
        _, archive_path = self.file_manager.resolve_safe_path(root_id, rel_path)
        if not archive_path.is_file():
            raise FileError(404, "Archive file not found")
        kind = archive_kind(archive_path.name)
        if kind is None:
            raise FileError(400, f"Unsupported archive format: {archive_path.name}")
        if mode not in {"here", "folder"}:
            raise FileError(400, "Invalid extraction mode")
        if kind in {"7z", "rar"}:
            _find_extractor(kind)

        self._prune_old()
        job_id = uuid.uuid4().hex[:12]
        job: dict[str, Any] = {
            "id": job_id,
            "name": archive_path.name,
            "root": root_id,
            "mode": mode,
            "status": "running",
            "files_done": 0,
            "files_total": 0,
            "percent": 0,
            "target": "",
            "error": "",
        }
        self._jobs[job_id] = job
        loop = asyncio.get_running_loop()

        last_emit = 0.0
        last_pct = -1

        def notify_threadsafe() -> None:
            if on_update is not None:
                snap = dict(job)
                loop.call_soon_threadsafe(lambda s=snap: asyncio.create_task(on_update(s)))

        def progress_cb(done: int, total: int) -> None:
            nonlocal last_emit, last_pct
            pct = int((done * 100) / total) if total > 0 else 0
            job["files_done"] = done
            job["files_total"] = total
            job["percent"] = pct
            now = os.times().elapsed
            if done == 0 or done >= total or pct - last_pct >= 2 or (now - last_emit) >= 0.15:
                last_emit = now
                last_pct = pct
                notify_threadsafe()

        async def runner() -> None:
            try:
                target_name = await asyncio.to_thread(
                    extract_archive_sync,
                    self.file_manager,
                    archive_path,
                    archive_path.parent,
                    mode,
                    progress_cb,
                )
                job["status"] = "done"
                job["percent"] = 100
                job["target"] = target_name
            except FileError as exc:
                job["status"] = "error"
                job["error"] = exc.message
            except asyncio.CancelledError:
                job["status"] = "cancelled"
                job["error"] = "Cancelled"
                raise
            except Exception as exc:
                job["status"] = "error"
                job["error"] = str(exc)
            finally:
                self._tasks.pop(job_id, None)
                if on_update is not None:
                    await on_update(dict(job))

        self._tasks[job_id] = asyncio.create_task(runner())
        return dict(job)

    async def cancel_all(self) -> None:
        """Cancel any active extraction tasks on server shutdown."""
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
