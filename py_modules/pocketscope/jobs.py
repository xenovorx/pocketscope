"""Persistent background jobs (extractions now, downloads later) and idle inhibition.

``JobManager`` keeps every long-running job in ``<settings>/jobs.json`` with a
capped per-job log in ``<settings>/job-logs/<id>.log``, so a phone that locks,
reloads or switches tabs can always fetch the current state again. Nothing
polls while no job runs: progress, WebSocket pushes and saves only happen when
a job reports something.

``IdleInhibitor`` holds a ``systemd-inhibit --what=idle`` lock only while at
least one job is active.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import tempfile
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable

ACTIVE_STATUSES = frozenset({"queued", "running"})
FINISHED_STATUSES = frozenset({"done", "error", "cancelled", "interrupted"})
# Paused jobs are neither active (no idle lock) nor finished (never pruned).
PAUSED = "paused"
IDLE_STATUSES = FINISHED_STATUSES | {PAUSED}

KEEP_FINISHED = 30
LOG_CAP_BYTES = 256 * 1024
LOG_TRIM_TO_BYTES = 192 * 1024
PUSH_INTERVAL = 0.25  # ~4 Hz WebSocket pushes per job while it reports progress
SAVE_INTERVAL = 2.0  # progress-only changes are written to jobs.json at most this often
KILL_GRACE = 3.0

_PUBLIC_FIELDS = (
    "id",
    "kind",
    "title",
    "status",
    "percent",
    "detail",
    "speed_bps",
    "eta_s",
    "bytes_done",
    "bytes_total",
    "root",
    "path",
    "target",
    "created_at",
    "updated_at",
    "finished_at",
    "error",
    "meta",
)

Listener = Callable[[dict[str, Any]], Awaitable[None]]

# URLs in titles, logs and errors lose their query string, fragment and
# user:password@ part (signed links, tracker passkeys, tokens).
_URL_RE = re.compile(r"\b((?:https?|ftp|udp|wss?)://)(?:[^\s/@]*@)?([^\s?#]*)(?:[?#][^\s]*)?", re.I)
_MAGNET_RE = re.compile(r"magnet:\?[^\s]*", re.I)
_BTIH_RE = re.compile(r"xt=urn:btih:([A-Za-z0-9]+)", re.I)


def redact_text(text: str) -> str:
    """Strip query strings/credentials from URLs and trackers from magnets."""
    if not text or ("://" not in text and "magnet:" not in text.lower()):
        return text

    def magnet(m: re.Match[str]) -> str:
        h = _BTIH_RE.search(m.group(0))
        return f"magnet:?xt=urn:btih:{h.group(1)}" if h else "magnet:?…"

    def url(m: re.Match[str]) -> str:
        tail = m.group(0)[len(m.group(1)) :]
        hidden = "?…" if ("?" in tail or "#" in tail) else ""
        return f"{m.group(1)}{m.group(2)}{hidden}"

    return _URL_RE.sub(url, _MAGNET_RE.sub(magnet, text))


class JobCancelled(Exception):
    """Raised inside a job runner when the job was cancelled (or paused)."""


def _pid_matches(pid: int, proc_name: str) -> bool:
    """True if ``pid`` is alive and its command line still names ``proc_name``
    (guards against PID reuse after a restart)."""
    if pid <= 1:
        return False
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    if not raw:
        return False
    argv0 = raw.split(b"\x00", 1)[0].decode("utf-8", "replace")
    return not proc_name or os.path.basename(argv0) == proc_name


def kill_process_group(pgid: int, sig: int = signal.SIGTERM) -> bool:
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


class JobContext:
    """Handle a job runner uses to report progress, log and register processes.

    ``update``/``log`` must be called on the event loop; the ``*_threadsafe``
    variants (and ``progress``) are for worker threads.
    """

    def __init__(self, manager: "JobManager", job_id: str, loop: asyncio.AbstractEventLoop) -> None:
        self.manager = manager
        self.job_id = job_id
        self.loop = loop
        self.cancel_event = threading.Event()
        self.pause_requested = False
        self._last_progress = 0.0

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    @property
    def stopping_for_good(self) -> bool:
        """Cancelled by the user (not paused, not stopped by an unload): the
        runner may throw away partial data."""
        return self.cancel_event.is_set() and not self.pause_requested and not self.manager.shutting_down

    def check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise JobCancelled()

    def update(self, **fields: Any) -> None:
        self.manager.update(self.job_id, **fields)

    def log(self, line: str) -> None:
        self.manager.log(self.job_id, line)

    def update_threadsafe(self, **fields: Any) -> None:
        self.loop.call_soon_threadsafe(lambda: self.manager.update(self.job_id, **fields))

    def log_threadsafe(self, line: str) -> None:
        self.loop.call_soon_threadsafe(lambda: self.manager.log(self.job_id, line))

    def progress(self, force: bool = False, **fields: Any) -> None:
        """Thread-safe progress report, rate-limited to ~10/s at the source and
        raising ``JobCancelled`` once the job is cancelled."""
        self.check_cancel()
        now = time.monotonic()
        if not force and now - self._last_progress < 0.1:
            return
        self._last_progress = now
        self.update_threadsafe(**fields)

    def attach_process(self, pid: int, proc_name: str) -> None:
        """Record the detached process (its own session, so pgid == pid)."""
        self.manager._attach_process(self.job_id, pid, proc_name)

    def detach_process(self) -> None:
        self.manager._detach_process(self.job_id)


class _Runtime:
    __slots__ = ("ctx", "task", "pgid", "kill_handle")

    def __init__(self, ctx: JobContext) -> None:
        self.ctx = ctx
        self.task: asyncio.Task[None] | None = None
        self.pgid = 0
        self.kill_handle: asyncio.TimerHandle | None = None


class IdleInhibitor:
    """Hold ``systemd-inhibit --what=idle`` while ``update(active > 0)``.

    Runs ``systemd-inhibit … sleep infinity`` in its own session and kills it
    when the last job ends. Fails softly (``error`` is set, logged once per
    activation) when ``systemd-inhibit`` is missing or logind refuses.
    """

    def __init__(
        self,
        enabled: Callable[[], bool] | None = None,
        logger: logging.Logger | None = None,
        command: list[str] | None = None,
        pidfile: str | os.PathLike[str] | None = None,
    ) -> None:
        self._enabled = enabled or (lambda: True)
        self.logger = logger or logging.getLogger("pocketscope")
        self._command = command
        self.pidfile = Path(pidfile) if pidfile else None
        self._proc: asyncio.subprocess.Process | None = None
        self._want = False
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self.error = ""
        self._cleanup_stale()

    def _cleanup_stale(self) -> None:
        """Kill a lock left behind by an instance that was SIGKILLed."""
        if self.pidfile is None:
            return
        try:
            pid = int(self.pidfile.read_text().strip() or 0)
        except (OSError, ValueError):
            return
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            cmdline = b""
        if _pid_matches(pid, "systemd-inhibit") and b"--who=PocketScope" in cmdline:
            kill_process_group(pid, signal.SIGTERM)
            self.logger.info("Removed a stale idle inhibit (pid %s)", pid)
        self._clear_pidfile()

    def _clear_pidfile(self) -> None:
        if self.pidfile is not None:
            try:
                self.pidfile.unlink()
            except OSError:
                pass

    def release_now(self) -> None:
        """Synchronously drop the lock (first step of unload, can't hang)."""
        self._want = False
        proc = self._proc
        if proc is not None and proc.returncode is None:
            kill_process_group(proc.pid, signal.SIGTERM)
            self.logger.info("Idle inhibit released (unload)")
        self._clear_pidfile()

    @property
    def active(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def _build_command(self) -> list[str] | None:
        if self._command is not None:
            return list(self._command)
        exe = shutil.which("systemd-inhibit")
        if not exe:
            return None
        sleep_exe = shutil.which("sleep") or "sleep"
        return [
            exe,
            "--what=idle",
            "--who=PocketScope",
            "--why=Active background job",
            "--mode=block",
            sleep_exe,
            "infinity",
        ]

    def update(self, active_jobs: int) -> None:
        want = active_jobs > 0 and bool(self._enabled())
        self._want = want
        if want == self.active:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._sync())

    async def wait_idle(self) -> None:
        """Wait until pending start/stop work has finished (tests, shutdown)."""
        while self._task is not None and not self._task.done():
            await asyncio.shield(self._task)

    async def _sync(self) -> None:
        async with self._lock:
            while True:
                if self._want and not self.active:
                    if not await self._start():
                        return
                elif not self._want and self._proc is not None:
                    await self._stop()
                else:
                    return

    async def _start(self) -> bool:
        cmd = self._build_command()
        if not cmd:
            self.error = "systemd-inhibit not found"
            self.logger.info("Idle inhibit unavailable: %s", self.error)
            self._want = False
            return False
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            self.error = f"systemd-inhibit failed to start: {exc}"
            self.logger.warning(self.error)
            self._want = False
            return False
        # Record it before the first await: an unload during the 0.5 s check
        # below must still find (and kill) this process.
        self._proc = proc
        if self.pidfile is not None:
            try:
                self.pidfile.parent.mkdir(parents=True, exist_ok=True)
                self.pidfile.write_text(f"{proc.pid}\n")
            except OSError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            self.error = ""
            self.logger.info("Idle inhibit held (systemd-inhibit pid %s)", proc.pid)
            return True
        # Exited early: refused by logind, or killed by release_now().
        if self._proc is proc:
            self._proc = None
        self._clear_pidfile()
        if not self._want:
            return False
        err = b""
        if proc.stderr is not None:
            try:
                err = await asyncio.wait_for(proc.stderr.read(2048), timeout=0.5)
            except asyncio.TimeoutError:
                pass
        self.error = (err.decode("utf-8", "replace").strip() or f"exit code {proc.returncode}")[:300]
        self.logger.warning("Idle inhibit refused: %s", self.error)
        self._want = False
        return False

    async def _stop(self) -> None:
        proc = self._proc
        self._proc = None
        self._clear_pidfile()
        if proc is None or proc.returncode is not None:
            return
        kill_process_group(proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            kill_process_group(proc.pid, signal.SIGKILL)
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
        self.logger.info("Idle inhibit released")

    async def close(self) -> None:
        self._want = False
        if self._task is not None and not self._task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=1.5)
            except (asyncio.TimeoutError, Exception):
                pass
        async with self._lock:
            await self._stop()


class JobManager:
    """Persistent registry and runner for detached background jobs."""

    def __init__(
        self,
        state_dir: str | os.PathLike[str],
        logger: logging.Logger | None = None,
        inhibitor: IdleInhibitor | None = None,
        resumers: dict[str, Callable[[dict[str, Any]], bool]] | None = None,
        removers: dict[str, Callable[[dict[str, Any]], None]] | None = None,
    ) -> None:
        self.dir = Path(state_dir)
        self.path = self.dir / "jobs.json"
        self.log_dir = self.dir / "job-logs"
        self.logger = logger or logging.getLogger("pocketscope")
        self.inhibitor = inhibitor
        self._resumers = dict(resumers or {})
        # kind -> fn(job): throw away a job's leftovers (partial downloads)
        # when it is removed or pruned. Kinds can also be added later.
        self.removers: dict[str, Callable[[dict[str, Any]], None]] = dict(removers or {})
        self._jobs: dict[str, dict[str, Any]] = {}
        self._runtime: dict[str, _Runtime] = {}
        self._listeners: list[Listener] = []
        self._log_buf: dict[str, list[str]] = {}
        self._push_pending: set[str] = set()
        self._last_push: dict[str, float] = {}
        self._push_handle: asyncio.TimerHandle | None = None
        self._save_handle: asyncio.TimerHandle | None = None
        self._speed: dict[str, tuple[float, int, float]] = {}
        self._bg: set[asyncio.Task[Any]] = set()
        self._shutting_down = False
        self._load()

    # ------------------------------------------------------------------ state

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            self.logger.warning("Ignoring unreadable jobs.json: %s", exc)
            return
        jobs = raw.get("jobs") if isinstance(raw, dict) else None
        if not isinstance(jobs, list):
            return
        changed = False
        now = time.time()
        for job in jobs:
            if not isinstance(job, dict) or not isinstance(job.get("id"), str):
                continue
            self._jobs[job["id"]] = job
            if job.get("status") in ACTIVE_STATUSES:
                changed = True
                self._recover(job, now)
            cleanup = job.pop("_cleanup", None)
            if job.get("status") in FINISHED_STATUSES and isinstance(cleanup, str):
                # Left by shutdown_now(): the staging dir of a job stopped at unload.
                changed = True
                self._remove_cleanup_dir(cleanup)
            elif cleanup is not None:
                job["_cleanup"] = cleanup
        self._prune()
        if changed:
            self._save_now()

    def _recover(self, job: dict[str, Any], now: float) -> None:
        """A job that was active when the plugin stopped."""
        pid = int(job.get("_pid") or 0)
        alive = _pid_matches(pid, str(job.get("_proc") or ""))
        resumer = self._resumers.get(str(job.get("kind")))
        if alive and resumer is not None and resumer(job):
            job["detail"] = "Still running after a PocketScope restart"
            return
        if alive:
            # Nobody can collect its output any more (e.g. an extractor writing
            # into a staging dir): stop it rather than leave it running blind.
            kill_process_group(pid, signal.SIGKILL)
        job["status"] = "interrupted"
        job["error"] = "PocketScope stopped while this job was running"
        job["finished_at"] = now
        job["updated_at"] = now
        job.pop("_pid", None)
        job.pop("_proc", None)
        cleanup = job.pop("_cleanup", None)
        if isinstance(cleanup, str):
            self._remove_cleanup_dir(cleanup)

    @staticmethod
    def _remove_cleanup_dir(path_str: str) -> None:
        p = Path(path_str)
        # Only ever remove PocketScope's own hidden staging folders.
        if p.name.startswith(".pocketscope-") and p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)

    def _prune(self) -> None:
        # Jobs whose meta says "keep" (an install waiting for Finish/Abort, a
        # temporary Steam shortcut not removed yet) are never pruned.
        finished = sorted(
            (
                j
                for j in self._jobs.values()
                if j.get("status") in FINISHED_STATUSES and not (j.get("meta") or {}).get("keep")
            ),
            key=lambda j: j.get("finished_at") or j.get("updated_at") or 0,
            reverse=True,
        )
        for old in finished[KEEP_FINISHED:]:
            self._jobs.pop(old["id"], None)
            self._run_remover(old)
            self._delete_log(old["id"])

    def _run_remover(self, job: dict[str, Any]) -> None:
        remover = self.removers.get(str(job.get("kind")))
        if remover is None:
            return
        try:
            remover(job)
        except Exception as exc:  # noqa: BLE001 - cleanup must not break removal
            self.logger.warning("Cleanup of job %s failed: %s", job.get("id"), exc)

    def _save_now(self) -> None:
        if self._save_handle is not None:
            self._save_handle.cancel()
            self._save_handle = None
        payload = {"version": 1, "jobs": list(self._jobs.values())}
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".jobs.", suffix=".tmp", dir=str(self.dir))
            try:
                os.chmod(tmp, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, separators=(",", ":"))
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as exc:
            self.logger.warning("Could not save jobs.json: %s", exc)

    def _save_soon(self) -> None:
        if self._save_handle is None:
            loop = asyncio.get_running_loop()
            self._save_handle = loop.call_later(SAVE_INTERVAL, self._save_now)

    # -------------------------------------------------------------------- logs

    def _log_path(self, job_id: str) -> Path:
        return self.log_dir / f"{job_id}.log"

    def _ensure_log_dir(self) -> None:
        """``job-logs/`` is private (0700): logs name files and download hosts."""
        self.log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not getattr(self, "_log_dir_checked", False):
            os.chmod(self.log_dir, 0o700)
            self._log_dir_checked = True

    def _delete_log(self, job_id: str) -> None:
        self._log_buf.pop(job_id, None)
        try:
            self._log_path(job_id).unlink()
        except OSError:
            pass

    def log(self, job_id: str, line: str) -> None:
        if job_id not in self._jobs:
            return
        line = redact_text(line.rstrip("\r\n"))
        if len(line) > 2000:
            line = line[:2000] + "…"
        stamp = time.strftime("%H:%M:%S")
        self._log_buf.setdefault(job_id, []).append(f"{stamp} {line}\n")
        self._schedule_push(job_id, immediate=False, push=False)

    def _flush_log(self, job_id: str) -> None:
        lines = self._log_buf.pop(job_id, None)
        if not lines:
            return
        path = self._log_path(job_id)
        try:
            self._ensure_log_dir()
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write("".join(lines))
            if path.stat().st_size > LOG_CAP_BYTES:
                self._trim_log(path)
        except OSError as exc:
            self.logger.debug("Job log write failed for %s: %s", job_id, exc)

    @staticmethod
    def _trim_log(path: Path) -> None:
        with open(path, "rb") as fh:
            fh.seek(-LOG_TRIM_TO_BYTES, os.SEEK_END)
            tail = fh.read()
        nl = tail.find(b"\n")
        if nl != -1:
            tail = tail[nl + 1 :]
        tmp = path.with_suffix(".log.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(b"[earlier output trimmed]\n" + tail)
        os.replace(tmp, path)

    def read_log(self, job_id: str, tail: int = 200) -> list[str] | None:
        if job_id not in self._jobs:
            return None
        self._flush_log(job_id)
        tail = max(1, min(int(tail), 2000))
        try:
            with open(self._log_path(job_id), "r", encoding="utf-8", errors="replace") as fh:
                return [ln.rstrip("\n") for ln in deque(fh, maxlen=tail)]
        except OSError:
            return []

    # ---------------------------------------------------------------- pushing

    def add_listener(self, listener: Listener) -> None:
        self._listeners.append(listener)

    def _emit(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if job is None or not self._listeners:
            return
        snap = self.public(job)
        loop = asyncio.get_running_loop()
        for listener in list(self._listeners):
            task = loop.create_task(listener(snap))
            self._bg.add(task)
            task.add_done_callback(self._bg.discard)

    def _schedule_push(self, job_id: str, immediate: bool, push: bool = True) -> None:
        """Push now on status changes; otherwise coalesce to ~4 Hz per job."""
        loop = asyncio.get_running_loop()
        now = loop.time()
        if push:
            if immediate or now - self._last_push.get(job_id, 0.0) >= PUSH_INTERVAL:
                self._push_pending.discard(job_id)
                self._last_push[job_id] = now
                self._flush_log(job_id)
                self._emit(job_id)
                return
            self._push_pending.add(job_id)
        if self._push_handle is None:
            self._push_handle = loop.call_later(PUSH_INTERVAL, self._flush_pending)

    def _flush_pending(self) -> None:
        self._push_handle = None
        loop = asyncio.get_running_loop()
        for job_id in list(self._log_buf):
            self._flush_log(job_id)
        pending = list(self._push_pending)
        self._push_pending.clear()
        for job_id in pending:
            self._last_push[job_id] = loop.time()
            self._emit(job_id)

    # ------------------------------------------------------------------- API

    @staticmethod
    def public(job: dict[str, Any]) -> dict[str, Any]:
        return {k: job.get(k) for k in _PUBLIC_FIELDS}

    def get(self, job_id: str) -> dict[str, Any] | None:
        job = self._jobs.get(job_id)
        return self.public(job) if job else None

    def list(self) -> list[dict[str, Any]]:
        def key(j: dict[str, Any]) -> tuple[int, float]:
            st = j.get("status")
            group = 0 if st in ACTIVE_STATUSES else 1 if st == PAUSED else 2
            return (group, -(j.get("created_at") or 0))

        return [self.public(j) for j in sorted(self._jobs.values(), key=key)]

    def active_jobs(self) -> list[dict[str, Any]]:
        return [self.public(j) for j in self._jobs.values() if j.get("status") in ACTIVE_STATUSES]

    @property
    def active_count(self) -> int:
        return sum(1 for j in self._jobs.values() if j.get("status") in ACTIVE_STATUSES)

    @property
    def shutting_down(self) -> bool:
        return self._shutting_down

    def raw(self, job_id: str) -> dict[str, Any] | None:
        """The stored job including private ``_`` fields (for job owners)."""
        return self._jobs.get(job_id)

    def raw_jobs(self) -> list[dict[str, Any]]:
        return list(self._jobs.values())

    def save_soon(self) -> None:
        self._save_soon()

    def save_now(self) -> None:
        self._save_now()

    def create(
        self,
        kind: str,
        title: str,
        *,
        root: str = "",
        path: str = "",
        target: str = "",
        meta: dict[str, Any] | None = None,
        status: str = "running",
    ) -> dict[str, Any]:
        now = time.time()
        job_id = uuid.uuid4().hex[:12]
        job: dict[str, Any] = {
            "id": job_id,
            "kind": kind,
            "title": redact_text(title),
            "status": status,
            "percent": 0,
            "detail": "",
            "speed_bps": 0,
            "eta_s": None,
            "bytes_done": 0,
            "bytes_total": 0,
            "root": root,
            "path": path,
            "target": target,
            "created_at": now,
            "updated_at": now,
            "finished_at": None,
            "error": "",
            "meta": dict(meta or {}),
        }
        self._jobs[job_id] = job
        self._save_now()
        self._on_active_changed()
        self._schedule_push(job_id, immediate=True)
        return self.public(job)

    def update(self, job_id: str, **fields: Any) -> None:
        job = self._jobs.get(job_id)
        if job is None:
            return
        if job.get("status") in IDLE_STATUSES and "status" not in fields:
            return  # late progress from a worker thread after the job ended
        old_status = job.get("status")
        if isinstance(fields.get("error"), str):
            fields["error"] = redact_text(fields["error"])
        if isinstance(fields.get("title"), str):
            fields["title"] = redact_text(fields["title"])
        meta = fields.pop("meta", None)
        if isinstance(meta, dict):
            job["meta"].update(meta)
        for key, val in fields.items():
            if key in _PUBLIC_FIELDS or key.startswith("_"):
                job[key] = val
        now = time.time()
        job["updated_at"] = now
        if "bytes_done" in fields:
            self._update_speed(job, now)
        if isinstance(job.get("percent"), (int, float)):
            job["percent"] = max(0, min(100, int(job["percent"])))
        status_changed = job.get("status") != old_status
        if status_changed:
            if job["status"] in IDLE_STATUSES:
                job["speed_bps"] = 0
                job["eta_s"] = None
                self._speed.pop(job_id, None)
            if job["status"] in FINISHED_STATUSES:
                job["finished_at"] = now
                job["speed_bps"] = 0
                job["eta_s"] = None
                job.pop("_pid", None)
                job.pop("_proc", None)
                job.pop("_cleanup", None)
                self._speed.pop(job_id, None)
                self._prune()
            self._save_now()
            self._on_active_changed()
        else:
            self._save_soon()
        self._schedule_push(job_id, immediate=status_changed)

    def set_meta(
        self, job_id: str, detail: str | None = None, *, fields: dict[str, Any] | None = None, **meta: Any
    ) -> None:
        """Change ``meta`` (and optionally ``detail``) of any job, finished or
        not: follow-up actions on a finished job (an installer's Finish).
        ``fields`` may settle a finished job's ``status``/``error`` too."""
        job = self._jobs.get(job_id)
        if job is None:
            return
        job.setdefault("meta", {}).update(meta)
        if detail is not None:
            job["detail"] = detail
        for key in ("status", "error"):
            if fields and key in fields and job.get("status") not in ACTIVE_STATUSES:
                job[key] = fields[key]
        job["updated_at"] = time.time()
        self._save_now()
        self._schedule_push(job_id, immediate=True)

    def _update_speed(self, job: dict[str, Any], now: float) -> None:
        done = int(job.get("bytes_done") or 0)
        prev = self._speed.get(job["id"])
        if prev is None:
            self._speed[job["id"]] = (now, done, 0.0)
            return
        t0, d0, ema = prev
        dt = now - t0
        if dt < 0.5:
            return
        rate = max(0.0, (done - d0) / dt)
        ema = rate if ema == 0.0 else ema * 0.6 + rate * 0.4
        self._speed[job["id"]] = (now, done, ema)
        job["speed_bps"] = int(ema)
        total = int(job.get("bytes_total") or 0)
        job["eta_s"] = int((total - done) / ema) if ema > 0 and total > done else None

    def _on_active_changed(self) -> None:
        if self.inhibitor is not None and not self._shutting_down:
            self.inhibitor.update(self.active_count)

    def _attach_process(self, job_id: str, pid: int, proc_name: str) -> None:
        rt = self._runtime.get(job_id)
        if rt is not None:
            rt.pgid = pid
        job = self._jobs.get(job_id)
        if job is not None:
            job["_pid"] = pid
            job["_proc"] = proc_name
            self._save_now()
        if rt is not None and rt.ctx.cancelled:
            kill_process_group(pid, signal.SIGTERM)

    def _detach_process(self, job_id: str) -> None:
        rt = self._runtime.get(job_id)
        if rt is not None:
            rt.pgid = 0
            if rt.kill_handle is not None:
                rt.kill_handle.cancel()
                rt.kill_handle = None
        job = self._jobs.get(job_id)
        if job is not None:
            job.pop("_pid", None)
            job.pop("_proc", None)

    def start(
        self,
        kind: str,
        title: str,
        runner: Callable[[JobContext], Awaitable[dict[str, Any] | None]],
        **create_kwargs: Any,
    ) -> dict[str, Any]:
        """Create a job and run ``runner(ctx)`` in the background.

        The runner returns optional final fields (e.g. ``target``); raising
        ``JobCancelled`` → ``cancelled``; an exception with a ``message``
        attribute (``FileError``) → ``error`` with that text.
        """
        job = self.create(kind, title, **create_kwargs)
        return self.run_job(job["id"], runner)

    def resume(
        self,
        job_id: str,
        runner: Callable[[JobContext], Awaitable[dict[str, Any] | None]],
        detail: str = "Resuming…",
    ) -> dict[str, Any]:
        """Run a paused/stopped job again under the same id (downloads)."""
        job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if job_id in self._runtime or job.get("status") in ACTIVE_STATUSES:
            raise ValueError("Job is already running")
        job["finished_at"] = None
        self.update(job_id, status="running", error="", detail=detail)
        return self.run_job(job_id, runner)

    def run_job(
        self,
        job_id: str,
        runner: Callable[[JobContext], Awaitable[dict[str, Any] | None]],
    ) -> dict[str, Any]:
        job = self._jobs[job_id]
        loop = asyncio.get_running_loop()
        ctx = JobContext(self, job_id, loop)
        rt = _Runtime(ctx)
        self._runtime[job_id] = rt

        async def wrapper() -> None:
            final: dict[str, Any] = {}
            try:
                res = await runner(ctx)
                if ctx.cancelled:
                    raise JobCancelled()
                final = {"status": "done", "percent": 100, "error": "", **(res or {})}
            except JobCancelled:
                final = self._cancel_fields(ctx)
            except asyncio.CancelledError:
                final = self._cancel_fields(ctx)
                self.update(job_id, **final)
                raise
            except Exception as exc:  # noqa: BLE001 - every failure must end the job
                if ctx.cancelled:
                    final = self._cancel_fields(ctx)
                else:
                    msg = getattr(exc, "message", None) or str(exc) or exc.__class__.__name__
                    final = {"status": "error", "error": str(msg)}
                    self.log(job_id, f"ERROR: {msg}")
            finally:
                self._runtime.pop(job_id, None)
                if rt.kill_handle is not None:
                    rt.kill_handle.cancel()
            self.update(job_id, **final)

        rt.task = loop.create_task(wrapper())
        return self.get(job_id) or job

    def _cancel_fields(self, ctx: JobContext | None = None) -> dict[str, Any]:
        if self._shutting_down:
            return {"status": "interrupted", "error": "PocketScope stopped while this job was running"}
        if ctx is not None and ctx.pause_requested:
            return {"status": PAUSED, "error": "", "detail": "Paused"}
        return {"status": "cancelled", "error": "Cancelled"}

    def pause(self, job_id: str) -> bool:
        """Ask a running job to stop and keep its partial data (the runner
        must support it: downloads do, extractions don't)."""
        rt = self._runtime.get(job_id)
        if rt is None:
            return False
        rt.ctx.pause_requested = True
        rt.ctx.cancel_event.set()
        self.update(job_id, detail="Pausing…")
        return True

    def cancel(self, job_id: str) -> bool:
        """Request cancellation; kills the job's process group (TERM, then KILL)."""
        rt = self._runtime.get(job_id)
        if rt is None:
            return False
        rt.ctx.cancel_event.set()
        self.update(job_id, detail="Cancelling…")
        if rt.pgid:
            kill_process_group(rt.pgid, signal.SIGTERM)
            pgid = rt.pgid
            loop = asyncio.get_running_loop()
            rt.kill_handle = loop.call_later(KILL_GRACE, kill_process_group, pgid, signal.SIGKILL)
        return True

    def remove(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None:
            return False
        if job.get("status") in ACTIVE_STATUSES or job_id in self._runtime:
            raise ValueError("Job is still running")
        keep = (job.get("meta") or {}).get("keep")
        if keep:
            raise ValueError(str(keep))
        self._jobs.pop(job_id, None)
        self._run_remover(job)
        self._delete_log(job_id)
        self._last_push.pop(job_id, None)
        self._save_now()
        return True

    async def wait(self, job_id: str) -> None:
        rt = self._runtime.get(job_id)
        if rt is not None and rt.task is not None:
            await asyncio.gather(rt.task, return_exceptions=True)

    def shutdown_now(self) -> None:
        """Synchronous part of unload: everything that must happen even if the
        event loop never runs again.

        Decky 3.3.1's plugin-side socket loop busy-spins once the loader closes
        the socket during a stop, so after ``_unload``'s first real ``await``
        nothing else may run before the SIGKILL 5 s later. So: drop the idle
        lock, kill extractor process groups, mark running jobs ``interrupted``
        and save, all without awaiting. Staging dirs stay listed in
        ``_cleanup`` and are removed by the next start.
        """
        self._shutting_down = True
        if self.inhibitor is not None:
            self.inhibitor.release_now()
        now = time.time()
        for job_id, rt in list(self._runtime.items()):
            rt.ctx.cancel_event.set()
            if rt.pgid:
                kill_process_group(rt.pgid, signal.SIGKILL)
            job = self._jobs.get(job_id)
            if job is not None and job.get("status") in ACTIVE_STATUSES:
                job.update(
                    status="interrupted",
                    error="PocketScope stopped while this job was running",
                    finished_at=now,
                    updated_at=now,
                    speed_bps=0,
                    eta_s=None,
                )
                job.pop("_pid", None)
                job.pop("_proc", None)
        for job_id in list(self._log_buf):
            self._flush_log(job_id)
        self._save_now()

    async def shutdown(self, timeout: float = 2.0) -> None:
        """Stop every running job (marked ``interrupted``) and release the inhibitor."""
        started = time.monotonic()
        self.shutdown_now()
        tasks = [rt.task for rt in self._runtime.values() if rt.task is not None]
        if tasks and timeout <= 0:
            # Plugin unload: everything is already killed and saved; awaiting
            # here would hand control to Decky's spinning socket loop.
            for task in tasks:
                task.cancel()
            tasks = []
        if tasks:
            self.logger.info("Stopping %d running job(s)", len(tasks))
            done, pending = await asyncio.wait(tasks, timeout=timeout)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=1.0)
            self.logger.info(
                "Jobs stopped in %.2f s (%d needed a cancel)", time.monotonic() - started, len(pending)
            )
        if self._push_handle is not None:
            self._push_handle.cancel()
            self._flush_pending()
        for job_id in list(self._log_buf):
            self._flush_log(job_id)
        self._save_now()
        if self.inhibitor is not None:
            await self.inhibitor.close()
        self._shutting_down = False
