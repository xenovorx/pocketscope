"""Safe archive pre-inspection, staging extraction, and extract jobs."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import zipfile
from collections import deque
from pathlib import Path, PurePosixPath
from typing import Any

from .files import FileError, FileManager
from .jobs import JobContext, JobManager, kill_process_group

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
        timeout=300,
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
        timeout=300,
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
        timeout=300,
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
        timeout=300,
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




_PERCENT_RE = re.compile(r"^\s*(\d{1,3})%")
_SPLIT_RE = re.compile(rb"[\r\n\x08]+")
_MAX_LINE_BUF = 64 * 1024


def parse_progress_percent(line: str) -> int | None:
    """Percent from a ``7z -bsp1`` / ``unrar`` progress line (`` 45% 3 - name``)."""
    m = _PERCENT_RE.match(line)
    if not m:
        return None
    val = int(m.group(1))
    return val if 0 <= val <= 100 else None


def _extract_zip(
    archive_path: Path,
    staging: Path,
    file_manager: FileManager,
    dest_parent: Path,
    ctx: JobContext,
) -> None:
    try:
        zf = zipfile.ZipFile(archive_path, "r")
    except zipfile.BadZipFile as exc:
        raise FileError(400, f"Invalid zip archive: {exc}") from exc

    with zf:
        total_size = 0
        validated: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
        for info in zf.infolist():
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
        done_bytes = 0

        def report(idx: int, force: bool = False) -> None:
            pct = (done_bytes * 100 // total_size) if total_size else (idx * 100 // max(1, total_files))
            ctx.progress(
                force=force,
                percent=pct,
                bytes_done=done_bytes,
                bytes_total=total_size,
                detail=f"{idx}/{total_files} files",
                meta={"files_done": idx, "files_total": total_files},
            )

        report(0, force=True)
        for idx, (info, rel) in enumerate(validated, start=1):
            target = staging.joinpath(*rel.parts)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    while True:
                        buf = src.read(1024 * 1024)
                        if not buf:
                            break
                        dst.write(buf)
                        done_bytes += len(buf)
                        report(idx - 1)
            report(idx, force=idx == total_files)


def _extract_tar(
    archive_path: Path,
    staging: Path,
    file_manager: FileManager,
    dest_parent: Path,
    ctx: JobContext,
) -> None:
    try:
        tf = tarfile.open(archive_path, "r:*")
    except (tarfile.TarError, OSError) as exc:
        raise FileError(400, f"Invalid tar archive: {exc}") from exc

    with tf:
        total_size = 0
        validated: list[tarfile.TarInfo] = []
        for member in tf.getmembers():
            ctx.check_cancel()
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
        done_bytes = 0
        ctx.progress(force=True, percent=0, bytes_done=0, bytes_total=total_size,
                     detail=f"0/{total_files} files", meta={"files_done": 0, "files_total": total_files})

        for idx, member in enumerate(validated, start=1):
            try:
                tf.extract(member, path=staging, filter="data")
            except tarfile.FilterError as exc:
                raise FileError(400, f"Unsafe tar member blocked: {exc}") from exc
            done_bytes += max(0, member.size)
            pct = (done_bytes * 100 // total_size) if total_size else (idx * 100 // max(1, total_files))
            ctx.progress(
                force=idx == total_files,
                percent=pct,
                bytes_done=done_bytes,
                bytes_total=total_size,
                detail=f"{idx}/{total_files} files",
                meta={"files_done": idx, "files_total": total_files},
            )


def _external_command(kind: str, archive_path: Path, staging: Path) -> tuple[str, list[str], int, int]:
    """Pick the tool, pre-inspect the archive, and build the extract command.

    Returns ``(tool, cmd, total_files, total_size)``. Runs in a worker thread.
    """
    tool, exe = _find_extractor(kind)
    if tool == "7z":
        total_files, total_size = _inspect_7z_cli(exe, archive_path)
        cmd = [exe, "x", "-y", "-bsp1", "-bb1", f"-o{staging}", "--", str(archive_path)]
    elif tool == "bsdtar":
        total_files, total_size = _inspect_bsdtar(exe, archive_path)
        cmd = [exe, "-xvf", str(archive_path), "-C", str(staging)]
    elif tool == "unrar":
        total_files, total_size = _inspect_unrar(exe, archive_path)
        cmd = [exe, "x", "-o+", "-y", str(archive_path), f"{staging}/"]
    else:
        total_files, total_size = _inspect_tar_zst_cli(exe, archive_path)
        cmd = [exe, "--zstd", "-xvf", str(archive_path), "-C", str(staging)]
    return tool, cmd, total_files, total_size


async def run_extractor(
    cmd: list[str],
    ctx: JobContext,
    *,
    tool: str,
    total_files: int,
    total_size: int,
) -> None:
    """Run an external extractor detached (own session), streaming progress.

    ``7z -bsp1`` and ``unrar`` print ``NN%`` progress; ``bsdtar``/``tar -v``
    print one line per member, counted against ``total_files``. No overall
    timeout: a cancel kills the whole process group.
    """
    ctx.check_cancel()
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    ctx.attach_process(proc.pid, os.path.basename(cmd[0]))
    counts_members = tool in {"bsdtar", "tar_zst"}
    files_done = 0
    percent = 0
    tail: deque[str] = deque(maxlen=8)

    def handle(raw: bytes) -> None:
        nonlocal files_done, percent
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            return
        pct = parse_progress_percent(line)
        if pct is not None and not counts_members:
            if pct != percent:
                percent = pct
                ctx.update(
                    percent=pct,
                    bytes_done=total_size * pct // 100 if total_size else 0,
                    bytes_total=total_size,
                )
            return
        ctx.log(line)
        tail.append(line)
        if counts_members:
            files_done += 1
            pct = min(99, files_done * 100 // max(1, total_files))
            if pct != percent or files_done == total_files:
                percent = pct
                ctx.update(
                    percent=pct,
                    detail=f"{min(files_done, total_files)}/{total_files} files",
                    meta={"files_done": min(files_done, total_files), "files_total": total_files},
                )

    try:
        assert proc.stdout is not None
        buf = b""
        while True:
            chunk = await proc.stdout.read(8192)
            if not chunk:
                break
            buf += chunk
            parts = _SPLIT_RE.split(buf)
            buf = parts.pop()
            if len(buf) > _MAX_LINE_BUF:
                buf = buf[-_MAX_LINE_BUF:]
            for part in parts:
                handle(part)
        handle(buf)
        rc = await proc.wait()
    finally:
        if proc.returncode is None:
            kill_process_group(proc.pid, signal.SIGKILL)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
        ctx.detach_process()

    ctx.check_cancel()
    if rc != 0:
        msg = " | ".join(tail) if tail else f"exit code {rc}"
        raise FileError(500, f"Extraction failed: {msg[-400:]}")
    ctx.update(meta={"files_done": total_files, "files_total": total_files})


async def _extract_external(
    kind: str,
    archive_path: Path,
    staging: Path,
    file_manager: FileManager,
    dest_parent: Path,
    ctx: JobContext,
) -> None:
    ctx.update(detail="Inspecting archive…")
    tool, cmd, total_files, total_size = await asyncio.to_thread(
        _external_command, kind, archive_path, staging
    )
    file_manager.check_free_space(dest_parent, total_size)
    ctx.log(f"Extracting with {tool}: {total_files} entries, {total_size} bytes")
    ctx.update(
        percent=0,
        bytes_done=0,
        bytes_total=total_size,
        detail=f"0/{total_files} files" if tool in {"bsdtar", "tar_zst"} else f"{total_files} files",
        meta={"files_done": 0, "files_total": total_files, "tool": tool},
    )
    await run_extractor(cmd, ctx, tool=tool, total_files=total_files, total_size=total_size)


def _current_umask() -> int:
    """The process umask, read without changing it (``os.umask`` is
    process-wide, and this runs in a worker thread)."""
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("Umask:"):
                    return int(line.split()[1], 8)
    except (OSError, ValueError, IndexError):
        pass
    return 0o022


def _place(staging: Path, dest_parent: Path, mode: str, archive_name: str) -> Path:
    verify_staging_tree(staging)
    if mode == "folder":
        target_dir = _unique_folder(dest_parent, archive_stem(archive_name))
        os.replace(staging, target_dir)
        # mkdtemp made the staging dir 0700; give the result normal permissions.
        os.chmod(target_dir, 0o777 & ~_current_umask())
        return target_dir
    for child in list(staging.iterdir()):
        _merge_move(child, dest_parent / child.name)
    return dest_parent


async def extract_archive(
    file_manager: FileManager,
    archive_path: Path,
    dest_parent: Path,
    mode: str,
    ctx: JobContext,
) -> Path:
    """Pre-inspect, extract into a hidden sibling staging dir, verify the tree,
    then move it into place. Returns the folder the files ended up in."""
    kind = archive_kind(archive_path.name)
    if kind is None:
        raise FileError(400, f"Unsupported archive format: {archive_path.name}")
    if mode not in {"here", "folder"}:
        raise FileError(400, "Invalid extraction mode (expected 'here' or 'folder')")

    staging = Path(tempfile.mkdtemp(prefix=".pocketscope-extract-", dir=str(dest_parent)))
    ctx.update(_cleanup=str(staging))
    try:
        if kind == "zip":
            await asyncio.to_thread(_extract_zip, archive_path, staging, file_manager, dest_parent, ctx)
        elif kind == "tar":
            await asyncio.to_thread(_extract_tar, archive_path, staging, file_manager, dest_parent, ctx)
        elif kind == "tar_zst":
            try:
                await asyncio.to_thread(_extract_tar, archive_path, staging, file_manager, dest_parent, ctx)
            except FileError as exc:
                if exc.status != 400 or "Invalid tar archive" not in exc.message:
                    raise
                # Python without zstd support in tarfile: fall back to bsdtar/tar.
                await asyncio.to_thread(shutil.rmtree, staging, True)
                staging.mkdir()
                await _extract_external("tar_zst", archive_path, staging, file_manager, dest_parent, ctx)
        else:
            await _extract_external(kind, archive_path, staging, file_manager, dest_parent, ctx)

        ctx.check_cancel()
        ctx.update(detail="Finishing…")
        return await asyncio.to_thread(_place, staging, dest_parent, mode, archive_path.name)
    finally:
        if staging.exists():
            await asyncio.to_thread(shutil.rmtree, staging, True)


class ArchiveJobManager:
    """Starts archive extractions as ``extract`` jobs on the shared JobManager."""

    def __init__(self, file_manager: FileManager, jobs: JobManager) -> None:
        self.file_manager = file_manager
        self.jobs = jobs

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        """Job in the Phase 2 shape (``name``, ``files_done``…) for ``/api/fs/jobs``."""
        job = self.jobs.get(job_id)
        if job is None:
            return None
        meta = job.get("meta") or {}
        compat = dict(job)
        compat.update(
            name=meta.get("archive") or job.get("title", ""),
            mode=meta.get("mode", ""),
            files_done=meta.get("files_done", 0),
            files_total=meta.get("files_total", 0),
        )
        return compat

    async def start_extract(self, root_id: str, rel_path: str, mode: str = "folder") -> dict[str, Any]:
        """Validate archive + tool availability, then start the extraction job."""
        root_real, archive_path = self.file_manager.resolve_safe_path(root_id, rel_path)
        if not archive_path.is_file():
            raise FileError(404, "Archive file not found")
        kind = archive_kind(archive_path.name)
        if kind is None:
            raise FileError(400, f"Unsupported archive format: {archive_path.name}")
        if mode not in {"here", "folder"}:
            raise FileError(400, "Invalid extraction mode")
        if kind in {"7z", "rar"}:
            _find_extractor(kind)

        dest_parent = archive_path.parent
        self.file_manager.check_not_moving(archive_path)

        def rel_of(p: Path) -> str:
            rel = os.path.relpath(p, root_real)
            return "" if rel == "." else rel

        async def runner(ctx: JobContext) -> dict[str, Any]:
            ctx.log(f"Extract {archive_path.name} ({mode})")
            placed = await extract_archive(self.file_manager, archive_path, dest_parent, mode, ctx)
            target = rel_of(placed)
            ctx.log(f"Done → {target or '/'}")
            return {"target": target, "detail": f"→ {placed.name}"}

        return self.jobs.start(
            "extract",
            f"Extract {archive_path.name}",
            runner,
            root=root_id,
            path=rel_of(archive_path),
            target=rel_of(dest_parent),
            meta={"mode": mode, "archive": archive_path.name, "files_done": 0, "files_total": 0},
        )
