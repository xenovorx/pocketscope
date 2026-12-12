"""Moving a file or folder to another drive as a background ``move`` job.

A move on one drive is an instant rename (``FileManager.move``). Across drives
it is a copy and a delete, so it runs as a job, in an order that never loses
data:

1. **Check** the whole tree first: every file readable, every folder
   removable afterwards, no pipes/sockets/devices, no other drive mounted
   inside, links only where the destination can hold them, enough free space.
2. **Copy** into a hidden ``.pocketscope-move-*`` staging folder next to the
   destination (progress, speed, Cancel). Cancel or a crash only ever throws
   the staging folder away; the original is untouched.
3. **Sync** the destination drive, then put the copy in place (a rename on
   that drive) and sync the folder. From here the job can't be cancelled.
4. **Remove the original.**

While the job runs, its source and destination are registered in
``FileManager.moving``: other moves, renames, deletes, uploads, new folders,
extractions and downloads that would touch them are refused.
"""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import stat as stat_mod
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .files import FileError, FileManager, MovePlan
from .jobs import ACTIVE_STATUSES, JobContext, JobManager

CHUNK = 8 * 1024 * 1024
SPACE_CHECK_EVERY = 64 * 1024 * 1024
NO_CANCEL_MESSAGE = "Too late to cancel: the copy is finished and the original is being removed"
_NO_LINK_ERRNOS = (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS)


def _rel(path: Path, top: Path) -> str:
    return os.path.relpath(path, top.parent)


def _size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit in ("B", "KB") else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def _special(rel: str) -> FileError:
    return FileError(400, f"“{rel}” is a special file (pipe, socket or device): move this in Desktop Mode")


def _mounted(rel: str) -> FileError:
    return FileError(400, f"“{rel}” is another drive or volume mounted inside (a mount point): it can't be moved")


def _no_links(name: str) -> FileError:
    return FileError(
        400,
        f"The destination drive can't hold links (FAT32 or exFAT?), and “{name}” has some: "
        "move it to a drive formatted for Linux (ext4, btrfs)",
    )


@dataclass(frozen=True)
class Scan:
    total: int  # bytes in regular files
    count: int  # items, the top one included
    links: bool  # any symlink inside


def scan_tree(src: Path, ctx: JobContext | None = None) -> Scan:
    """Size up ``src`` (links not followed). Raises ``FileError`` for anything
    the copy can't reproduce or the delete afterwards can't remove, before a
    single byte is copied."""

    def no_remove(what: Path) -> FileError:
        return FileError(
            403, f"PocketScope can't remove “{_rel(what, src)}” afterwards (no permission), so it won't move it"
        )

    if not os.access(src.parent, os.W_OK | os.X_OK):
        raise no_remove(src)
    st = os.lstat(src)
    if stat_mod.S_ISLNK(st.st_mode):
        return Scan(0, 1, True)
    if stat_mod.S_ISREG(st.st_mode):
        if not os.access(src, os.R_OK):
            raise FileError(403, f"PocketScope can't read “{src.name}”")
        return Scan(int(st.st_size), 1, False)
    if not stat_mod.S_ISDIR(st.st_mode):
        raise _special(src.name)
    if st.st_dev != os.lstat(src.parent).st_dev:
        raise _mounted(src.name)

    dev = st.st_dev
    total = 0
    count = 1
    links = False
    stack = [src]
    while stack:
        cur = stack.pop()
        if not os.access(cur, os.R_OK | os.X_OK):
            raise FileError(403, f"PocketScope can't read the folder “{_rel(cur, src)}”")
        if not os.access(cur, os.W_OK):
            raise no_remove(cur)
        with os.scandir(cur) as it:
            for entry in it:
                est = entry.stat(follow_symlinks=False)
                count += 1
                if stat_mod.S_ISDIR(est.st_mode):
                    if est.st_dev != dev:
                        raise _mounted(_rel(Path(entry.path), src))
                    stack.append(Path(entry.path))
                elif stat_mod.S_ISREG(est.st_mode):
                    if not os.access(entry.path, os.R_OK):
                        raise FileError(403, f"PocketScope can't read “{_rel(Path(entry.path), src)}”")
                    total += int(est.st_size)
                elif stat_mod.S_ISLNK(est.st_mode):
                    links = True
                else:
                    raise _special(_rel(Path(entry.path), src))
                if ctx is not None and count % 64 == 0:
                    ctx.progress(detail=f"Checking… {count} items")  # also notices Cancel
    return Scan(total, count, links)


def _copy_meta(st: os.stat_result, dst: Path, link: bool = False) -> None:
    """Permission bits and times; drives without Unix modes (exFAT/FAT SD
    cards) refuse chmod, which is fine."""
    if not link:
        try:
            os.chmod(dst, st.st_mode & 0o777)
        except OSError:
            pass
    try:
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=not link)
    except (OSError, NotImplementedError):
        pass


def _rmtree_staging(path: Path) -> None:
    """Remove a staging folder even where a copied folder kept a read-only mode."""

    def unlock(func: Any, p: str, _exc: BaseException) -> None:
        try:
            os.chmod(os.path.dirname(p), 0o700)
            if os.path.isdir(p) and not os.path.islink(p):
                os.chmod(p, 0o700)
                shutil.rmtree(p, ignore_errors=True)
            else:
                func(p)
        except OSError:
            pass

    if path.exists():
        shutil.rmtree(path, onexc=unlock)


def _syncfs(folder: Path) -> None:
    """Flush the drive holding ``folder`` (not every drive, like ``os.sync``)."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            import ctypes

            libc = ctypes.CDLL(None, use_errno=True)
            if libc.syncfs(fd) == 0:
                return
        except (ImportError, OSError, AttributeError):
            pass
        os.sync()
    finally:
        os.close(fd)


def _fsync_dir(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _check_links(staging: Path, name: str) -> None:
    probe = staging / ".link-probe"
    try:
        os.symlink("probe", probe)
    except OSError as exc:
        if exc.errno in _NO_LINK_ERRNOS:
            raise _no_links(name) from exc
        raise
    os.unlink(probe)


class _Copier:
    """Copies a tree with progress, cancel checks and a free-space guard."""

    def __init__(self, fm: FileManager, ctx: JobContext | None, total: int, space_dir: Path, top: Path) -> None:
        self.fm = fm
        self.ctx = ctx
        self.total = total
        self.space_dir = space_dir
        self.top = top
        self.dev = os.lstat(top).st_dev
        self.done = 0
        self.items = 0
        self._next_space_check = SPACE_CHECK_EVERY

    def _report(self) -> None:
        if self.ctx is None:
            return
        pct = self.done * 100 // self.total if self.total else 0
        self.ctx.progress(bytes_done=self.done, percent=min(99, pct))

    def _check_cancel(self) -> None:
        if self.ctx is not None:
            self.ctx.check_cancel()

    def copy_file(self, src: Path, dst: Path, st: os.stat_result) -> None:
        with open(src, "rb") as fin:
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                in_fd = fin.fileno()
                offset = 0
                use_sendfile = True
                while True:
                    self._check_cancel()
                    if use_sendfile:
                        try:
                            n = os.sendfile(fd, in_fd, offset, CHUNK)
                        except OSError as exc:
                            if offset == 0 and exc.errno in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
                                use_sendfile = False
                                continue
                            raise
                    else:
                        buf = os.pread(in_fd, CHUNK, offset)
                        n = len(buf)
                        view = memoryview(buf)
                        while view:
                            written = os.write(fd, view)
                            view = view[written:]
                    if n == 0:
                        break
                    offset += n
                    self.done += n
                    if self.done >= self._next_space_check:
                        self.fm.check_free_space(self.space_dir)
                        self._next_space_check = self.done + SPACE_CHECK_EVERY
                    self._report()
            finally:
                os.close(fd)
        _copy_meta(st, dst)

    def copy(self, src: Path, dst: Path) -> None:
        """Copy ``src`` (file, link or folder, links kept as links) to ``dst``."""
        self._check_cancel()
        st = os.lstat(src)
        self.items += 1
        if stat_mod.S_ISLNK(st.st_mode):
            try:
                os.symlink(os.readlink(src), dst)
            except OSError as exc:
                if exc.errno in _NO_LINK_ERRNOS:
                    raise _no_links(self.top.name) from exc
                raise
            _copy_meta(st, dst, link=True)
        elif stat_mod.S_ISREG(st.st_mode):
            self.copy_file(src, dst, st)
        elif stat_mod.S_ISDIR(st.st_mode):
            if st.st_dev != self.dev:
                raise _mounted(_rel(src, self.top))
            os.mkdir(dst, 0o700)
            with os.scandir(src) as it:
                names = [e.name for e in it]
            for name in names:
                self.copy(src / name, dst / name)
            _copy_meta(st, dst)  # after the children, or their writes change the times
        else:
            raise _special(_rel(src, self.top))


def _place(staging: Path, plan: MovePlan) -> None:
    """Rename the finished copy out of the staging folder into place."""
    if os.path.lexists(plan.dest):
        raise FileError(409, f"“{plan.src.name}” appeared in the destination meanwhile: nothing was moved")
    os.rename(staging / plan.src.name, plan.dest)
    os.rmdir(staging)


def _remove_original(plan: MovePlan) -> None:
    try:
        if plan.is_dir:
            shutil.rmtree(plan.src)
        else:
            os.unlink(plan.src)
    except OSError as exc:
        raise FileError(
            500,
            f"Moved, but the original could not be removed completely ({exc.strerror or exc}): "
            f"delete what is left of “{plan.src.name}” by hand",
        ) from exc


class MoveJobManager:
    """Starts moves to another drive as ``move`` jobs on the shared JobManager."""

    def __init__(self, file_manager: FileManager, jobs: JobManager) -> None:
        self.fm = file_manager
        self.jobs = jobs

    def check_jobs_not_using(self, plan: MovePlan) -> None:
        """409 when the item to be moved is, or contains, the file or folder
        another running job (download, extraction, install…) works on. Its
        other neighbours stay movable. Running moves are in ``fm.moving``."""
        src = str(plan.src)
        for job in self.jobs.raw_jobs():
            if job.get("status") not in ACTIVE_STATUSES or not job.get("root") or job.get("kind") == "move":
                continue
            for rel in {job.get("target") or "", job.get("path") or ""}:
                try:
                    _, p = self.fm.resolve_safe_path(str(job["root"]), str(rel))
                except FileError:
                    continue
                if str(p) == src or str(p).startswith(src.rstrip("/") + "/"):
                    raise FileError(409, f"“{job.get('title') or 'A job'}” is using this: wait until it is done")

    async def start_move(self, plan: MovePlan) -> dict[str, Any]:
        self.fm.check_not_moving(plan.src, plan.dest)
        where = self.fm.root_label(plan.dest_root) + (f" / {plan.dest_rel}" if plan.dest_rel else "")
        key = ""

        async def runner(ctx: JobContext) -> dict[str, Any]:
            try:
                return await run(ctx)
            finally:
                self.fm.moving.pop(key, None)

        async def run(ctx: JobContext) -> dict[str, Any]:
            ctx.log(f"Move {plan.src} → {plan.dest_dir} (another drive: copy, then remove the original)")
            ctx.update(detail="Checking…", meta={"indeterminate": True})
            try:
                scan = await asyncio.to_thread(scan_tree, plan.src, ctx)
            except OSError as exc:
                raise FileError(500, f"Could not check “{plan.src.name}”: {exc.strerror or exc}") from exc
            try:
                self.fm.check_free_space(plan.dest_dir, scan.total)
            except FileError as exc:
                if exc.status != 507:
                    raise
                raise FileError(
                    507,
                    f"Not enough free space there: the move needs {_size(scan.total)} "
                    f"(plus {_size(self.fm.min_free_bytes)} to spare)",
                ) from exc
            ctx.log(f"{scan.count} items, {scan.total} bytes")

            staging = Path(tempfile.mkdtemp(prefix=".pocketscope-move-", dir=str(plan.dest_dir)))
            ctx.update(_cleanup=str(staging))
            self.jobs.save_now()  # a crash in the next seconds still removes it at the next start
            try:
                if scan.links:
                    await asyncio.to_thread(_check_links, staging, plan.src.name)
                ctx.update(bytes_total=scan.total, detail="Copying…", meta={"indeterminate": False, "items": scan.count})
                copier = _Copier(self.fm, ctx, scan.total, plan.dest_dir, plan.src)
                try:
                    await asyncio.to_thread(copier.copy, plan.src, staging / plan.src.name)
                except OSError as exc:
                    raise FileError(500, f"Copy failed: {exc.strerror or exc}") from exc
                if copier.done != scan.total or copier.items != scan.count:
                    raise FileError(
                        409,
                        "Files changed while copying (is a game or app using them?): nothing was moved. "
                        "Close it and try again",
                    )
                # Two updates: one with bytes_done recomputes the speed.
                ctx.update(bytes_done=scan.total, percent=99)
                ctx.update(detail="Saving to disk…", speed_bps=0, eta_s=None)
                await asyncio.to_thread(_syncfs, plan.dest_dir)
                ctx.check_cancel()
                # Point of no return. No await between the last cancel check
                # and this, so a Cancel can't slip in: it is refused from now.
                ctx.manager.set_meta(ctx.job_id, "Finishing…", no_cancel=True)
                try:
                    await asyncio.to_thread(_place, staging, plan)
                    await asyncio.to_thread(_fsync_dir, plan.dest_dir)
                except OSError as exc:
                    raise FileError(500, f"Could not put the copy in place: {exc.strerror or exc}") from exc
                ctx.update(_cleanup=None, detail="Removing the original…")
                self.jobs.save_now()
                ctx.log("Copy in place; removing the original")
                await asyncio.to_thread(_remove_original, plan)
            finally:
                if staging.exists():
                    await asyncio.to_thread(_rmtree_staging, staging)
            ctx.log(f"Done → {where}")
            return {"target": plan.dest_rel, "detail": f"Moved to {where}", "bytes_done": scan.total}

        job = self.jobs.create(
            "move",
            f"Move {plan.src.name}",
            root=plan.dest_root,
            path=plan.dest_item_rel,
            target=plan.dest_rel,
            meta={"src_root": plan.src_root, "src_path": plan.src_rel, "name": plan.src.name},
        )
        key = job["id"]
        self.fm.moving[key] = (str(plan.src), str(plan.dest))
        try:
            return self.jobs.run_job(key, runner)
        except BaseException:
            self.fm.moving.pop(key, None)
            raise
