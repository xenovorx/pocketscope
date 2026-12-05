"""Phase 9c: ``--user`` Flatpak manager (no root, no polkit).

* Every write goes to the **user** installation (``flatpak --user``);
  system Flatpaks are listed read-only ("update in Desktop Mode").
* Every ``flatpak`` call: ``--noninteractive -y`` where it applies,
  ``stdin=/dev/null``, untranslated output (``LC_ALL=C.UTF-8``: C's messages,
  but app names keep their UTF-8), and a clean environment (a PyInstaller
  ``LD_LIBRARY_PATH`` from Decky's loader is dropped).
* Install / update / uninstall run as detached ``JobManager`` jobs
  (``flatpak_install`` / ``flatpak_update`` / ``flatpak_uninstall``), one at a
  time (409 otherwise), cancelable (``killpg``) and stopped by
  ``JobManager.shutdown_now()`` through ``ctx.attach_process``.
* An app id must match ``APP_ID_RE`` before it reaches ``flatpak``, a URL or
  ``~/.var/app/<id>``; a folder grant only takes a path resolved by
  ``FileManager.resolve_safe_path`` (a root + path from the phone).
* NVIDIA hosts: the ``org.freedesktop.Platform.GL.nvidia-<driver>`` runtime
  (driver ``620.73.04`` → ``…GL.nvidia-620-73-04``) is looked for in the user
  **and** system installations (a ``--user`` app uses system runtimes too).
* Flathub search: ``POST https://flathub.org/api/v2/search`` (GET answers
  405) and ``GET /api/v2/appstream/<id>``, with the explicit CA bundle.
"""

from __future__ import annotations

import asyncio
import configparser
import logging
import os
import re
import shutil
import signal
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import aiohttp
from aiohttp import web

from .downloads import tls_context
from .files import FileError, FileManager
from .jobs import ACTIVE_STATUSES, JobCancelled, JobContext, JobManager
from .steam_cef import SteamError

APP_ID_RE = re.compile(r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_-]+){2,}$")
MAX_APP_ID = 255
NVIDIA_VERSION_RE = re.compile(r"^\d+(\.\d+)+$")
GL_NVIDIA_PREFIX = "org.freedesktop.Platform.GL.nvidia-"
FLATHUB_REPO = "https://dl.flathub.org/repo/flathub.flatpakrepo"
FLATHUB_API = "https://flathub.org/api/v2"
FLATHUB_APP_URL_RE = re.compile(
    r"^https?://(?:www\.)?flathub\.org/(?:[A-Za-z_-]{2,8}/)?apps/(?:details/)?([A-Za-z0-9_.-]+)/?(?:[?#].*)?$"
)
LOCAL_SUFFIXES = (".flatpak", ".flatpakref")
MAX_QUERY = 100
MAX_HITS = 30
MAX_ENTRY = 4096
# Free space before a write job: what Flathub says the app needs, plus room
# for a runtime it may pull in (unknown up front).
INSTALL_HEADROOM = 1024 * 1024 * 1024
UPDATE_HEADROOM = 512 * 1024 * 1024
RUN_TIMEOUT = 60.0
JOB_KINDS = ("flatpak_install", "flatpak_update", "flatpak_uninstall")
BUSY_MESSAGE = "Another Flatpak job is running"
SYSTEM_NOTE = "System Flatpak: update it in Desktop Mode"

_PROGRESS_OP_RE = re.compile(r"^(Installing|Updating|Uninstalling)(?: (\d+)/(\d+))?(?:…|\.\.\.|\?)?")
_PERCENT_RE = re.compile(r"(?<!\d)(\d{1,3})%")
_SIZE_RE = re.compile(r"^\s*([\d.]+)\s*(bytes|[kMGT]B)\s*$")
_SIZE_UNITS = {"bytes": 1, "kB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4}


def check_app_id(raw: Any) -> str:
    """The app id, or ``FileError(400)``: no flags, paths or ``host``."""
    app_id = str(raw or "").strip()
    if not app_id or len(app_id) > MAX_APP_ID or not APP_ID_RE.match(app_id):
        raise FileError(400, "Invalid Flatpak app id")
    return app_id


def app_id_from_input(raw: Any) -> str:
    """An app id from an id or a ``flathub.org/apps/<id>`` link."""
    text = str(raw or "").strip()
    m = FLATHUB_APP_URL_RE.match(text)
    return check_app_id(m.group(1) if m else text)


def gl_runtime_name(driver_version: str) -> str | None:
    """``570.124.04`` → ``org.freedesktop.Platform.GL.nvidia-570-124-04``."""
    ver = str(driver_version or "").strip()
    if not NVIDIA_VERSION_RE.match(ver):
        return None
    return GL_NVIDIA_PREFIX + ver.replace(".", "-")


def parse_size(text: str) -> int:
    m = _SIZE_RE.match(text or "")
    if not m:
        return 0
    try:
        return int(float(m.group(1)) * _SIZE_UNITS[m.group(2)])
    except (ValueError, KeyError):
        return 0


def parse_progress(line: str) -> tuple[int, int, int | None] | None:
    """``Installing 1/2… ███ 45%  1.2 MB/s`` → ``(step, steps, percent)``.

    Non-fancy flatpak (stdout not a tty) prints one such line per tick, with a
    newline; a lone op (``Installing…``) has no ``n/m``."""
    m = _PROGRESS_OP_RE.match(line.strip())
    if not m:
        return None
    step = int(m.group(2) or 1)
    steps = max(1, int(m.group(3) or 1))
    pm = _PERCENT_RE.search(line[m.end():])
    pct = min(100, int(pm.group(1))) if pm else None
    return step, steps, pct


def overall_percent(step: int, steps: int, pct: int | None) -> int:
    done = (max(1, min(step, steps)) - 1) * 100 + (pct or 0)
    return max(0, min(99, int(done / steps)))


def split_keyfile_list(value: str) -> list[str]:
    """A GKeyFile string list (``a;b\\;c;``) → raw items (escapes kept)."""
    items: list[str] = []
    cur = ""
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            cur += value[i : i + 2]
            i += 2
            continue
        if ch == ";":
            items.append(cur)
            cur = ""
        else:
            cur += ch
        i += 1
    if cur:
        items.append(cur)
    return [it for it in items if it]


def parse_filesystem_entry(raw: str) -> dict[str, Any]:
    """``!~/Games:ro`` → ``{entry, path, mode, negated}``."""
    negated = raw.startswith("!")
    body = raw[1:] if negated else raw
    mode = "rw"
    for suffix in (":ro", ":rw", ":create"):
        if body.endswith(suffix):
            mode, body = suffix[1:], body[: -len(suffix)]
            break
    return {"entry": raw, "path": body.replace("\\;", ";").replace("\\\\", "\\"), "mode": mode, "negated": negated}


def clean_env(base: dict[str, str] | None = None, uid: int | None = None) -> dict[str, str]:
    """Environment for ``flatpak``: untranslated, and without the PyInstaller
    library path Decky's loader may leave behind (``flatpak`` links glib,
    ostree, curl… from the system)."""
    env = dict(os.environ if base is None else base)
    orig = env.pop("LD_LIBRARY_PATH_ORIG", None)
    if orig is not None:
        env["LD_LIBRARY_PATH"] = orig
    elif "LD_LIBRARY_PATH" in env:
        kept = [p for p in env["LD_LIBRARY_PATH"].split(":") if p and "/_MEI" not in p]
        if kept:
            env["LD_LIBRARY_PATH"] = ":".join(kept)
        else:
            env.pop("LD_LIBRARY_PATH")
    for key in [k for k in env if k.startswith("LC_") or k == "LANGUAGE"]:
        env.pop(key)
    env["LC_ALL"] = "C.UTF-8"
    env["LANG"] = "C.UTF-8"
    if not env.get("HOME"):
        env["HOME"] = str(Path.home())
    uid = os.getuid() if uid is None else uid
    if not env.get("XDG_RUNTIME_DIR") and os.path.isdir(f"/run/user/{uid}"):
        # ``flatpak ps`` finds running apps under $XDG_RUNTIME_DIR/.flatpak.
        env["XDG_RUNTIME_DIR"] = f"/run/user/{uid}"
    return env


def _last_error(lines: list[str]) -> str:
    for line in reversed(lines):
        text = line.strip()
        if text.startswith(("error:", "Error:")) or text.startswith("Failed to "):
            return text.split(":", 1)[1].strip() if text.lower().startswith("error:") else text
    for line in reversed(lines):
        if line.strip() and not parse_progress(line):
            return line.strip()
    return "flatpak failed"


class FlatpakCli:
    """Runs ``flatpak`` (short read commands and long write jobs)."""

    def __init__(self, exe: str | None = None, env: dict[str, str] | None = None) -> None:
        self._exe = exe
        self._env = env

    @property
    def exe(self) -> str | None:
        if self._exe:
            return self._exe if os.access(self._exe, os.X_OK) else None
        for cand in ("/usr/bin/flatpak", "/bin/flatpak"):
            if os.access(cand, os.X_OK):
                return cand
        return shutil.which("flatpak")

    def env(self) -> dict[str, str]:
        return clean_env(self._env)

    def _need_exe(self) -> str:
        exe = self.exe
        if not exe:
            raise FileError(503, "Flatpak is not installed on this PC")
        return exe

    async def run(self, *args: str, timeout: float = RUN_TIMEOUT) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            self._need_exe(),
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self.env(),
            start_new_session=True,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            await proc.wait()
            raise FileError(504, f"flatpak {args[0] if args else ''} timed out") from None
        return (
            proc.returncode or 0,
            out.decode("utf-8", "replace"),
            err.decode("utf-8", "replace"),
        )

    async def spawn(self, *args: str) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            self._need_exe(),
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=self.env(),
            start_new_session=True,
        )


def _rows(text: str, cols: int) -> list[list[str]]:
    rows = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        parts += [""] * (cols - len(parts))
        rows.append([p.strip() for p in parts[:cols]])
    return rows


class FlatpakManager:
    def __init__(
        self,
        files: FileManager,
        jobs: JobManager,
        *,
        steam: Any = None,
        cli: FlatpakCli | None = None,
        home: Path | None = None,
        nvidia_version_file: str = "/sys/module/nvidia/version",
        api_base: str = FLATHUB_API,
        ssl: Any = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.files = files
        self.jobs = jobs
        self.steam = steam
        self.cli = cli or FlatpakCli()
        self.home = Path(home) if home is not None else files.home
        self.nvidia_version_file = nvidia_version_file
        self.api_base = api_base.rstrip("/")
        self._ssl = ssl
        self.logger = logger or logging.getLogger("pocketscope.flatpak")
        self._write_lock = asyncio.Lock()
        self._override_lock = asyncio.Lock()

    # ------------------------------------------------------------ plumbing

    def _ssl_ctx(self) -> Any:
        if self._ssl is None:
            self._ssl = tls_context()
        return self._ssl

    def user_dir(self) -> Path:
        env = self.cli.env()
        if env.get("FLATPAK_USER_DIR"):
            return Path(env["FLATPAK_USER_DIR"])
        data = env.get("XDG_DATA_HOME") or str(self.home / ".local" / "share")
        return Path(data) / "flatpak"

    def data_dir(self, app_id: str) -> Path:
        return self.home / ".var" / "app" / check_app_id(app_id)

    async def _read(self, *args: str, timeout: float = RUN_TIMEOUT) -> str:
        rc, out, err = await self.cli.run(*args, timeout=timeout)
        if rc != 0:
            raise FileError(502, (err.strip().splitlines() or ["flatpak failed"])[-1])
        return out

    def busy_job(self) -> dict[str, Any] | None:
        for job in self.jobs.raw_jobs():
            if job.get("kind") in JOB_KINDS and job.get("status") in ACTIVE_STATUSES:
                return self.jobs.public(job)
        return None

    def _check_not_busy(self) -> None:
        job = self.busy_job()
        if job is not None:
            raise FileError(409, BUSY_MESSAGE, {"job_id": job["id"]})

    def _check_space(self, needed: int) -> None:
        target = self.user_dir()
        while not target.exists() and target != target.parent:
            target = target.parent
        self.files.check_free_space(target, needed)

    # ------------------------------------------------------------- reading

    async def remotes(self, scope: str) -> list[dict[str, str]]:
        out = await self._read("remotes", f"--{scope}", "--columns=name,url")
        return [{"name": n, "url": u} for n, u in _rows(out, 2) if n]

    async def installed(self, scope: str, runtimes: bool = False) -> list[dict[str, Any]]:
        out = await self._read(
            "list",
            f"--{scope}",
            "--runtime" if runtimes else "--app",
            "--columns=application,name,version,branch,origin,size",
        )
        items = []
        for app_id, name, version, branch, origin, size in _rows(out, 6):
            if not app_id:
                continue
            items.append({
                "app_id": app_id,
                "name": name or app_id,
                "version": version,
                "branch": branch,
                "origin": origin,
                "size": size,
                "installation": scope,
            })
        return items

    async def running_apps(self) -> set[str]:
        try:
            out = await self._read("ps", "--columns=application")
        except FileError:
            return set()
        return {row[0] for row in _rows(out, 1) if row[0]}

    async def updates(self, scope: str) -> list[dict[str, Any]]:
        out = await self._read(
            "remote-ls", f"--{scope}", "--updates", "--columns=application,version,branch,download-size",
            timeout=120.0,
        )
        return [
            {"app_id": a, "version": v, "branch": b, "download_size": parse_size(s)}
            for a, v, b, s in _rows(out, 4)
            if a
        ]

    def nvidia_driver(self) -> str | None:
        try:
            ver = Path(self.nvidia_version_file).read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError):
            return None
        return ver if NVIDIA_VERSION_RE.match(ver) else None

    def gl_check(
        self, user_rt: list[dict[str, Any]], system_rt: list[dict[str, Any]], apps: int, flathub_user: bool
    ) -> dict[str, Any] | None:
        driver = self.nvidia_driver()
        if driver is None:
            return None
        want = gl_runtime_name(driver)
        have = {r["app_id"]: r["installation"] for r in user_rt + system_rt if r["app_id"].startswith(GL_NVIDIA_PREFIX)}
        ok = want in have
        out: dict[str, Any] = {
            "driver": driver,
            "runtime": want,
            "ok": ok,
            "found_in": have.get(want),
            "installed": sorted(have),
            "warning": None,
            "can_fix": False,
        }
        if not ok and apps:
            out["warning"] = (
                f"Flatpak apps may not start with the GPU: the NVIDIA driver is {driver}, "
                f"but its Flatpak runtime ({want}) isn't installed."
            )
            out["can_fix"] = flathub_user
        return out

    async def status(self, check_updates: bool = False) -> dict[str, Any]:
        exe = self.cli.exe
        if not exe:
            return {"available": False, "error": "Flatpak is not installed on this PC"}
        results = await asyncio.gather(
            self.remotes("user"),
            self.remotes("system"),
            self.installed("user"),
            self.installed("system"),
            self.installed("user", runtimes=True),
            self.installed("system", runtimes=True),
            self.running_apps(),
            return_exceptions=True,
        )
        errors = [getattr(r, "message", None) or str(r) for r in results if isinstance(r, BaseException)]
        user_remotes, system_remotes, user_apps, system_apps, user_rt, system_rt, running = (
            ([] if isinstance(r, BaseException) else r) for r in results
        )
        running = set(running)
        flathub_user = any(r["name"] == "flathub" for r in user_remotes)
        user_ids = {a["app_id"] for a in user_apps}

        def decorate(item: dict[str, Any], read_only: bool) -> dict[str, Any]:
            item["running"] = item["app_id"] in running
            item["read_only"] = read_only
            item["has_data"] = (self.home / ".var" / "app" / item["app_id"]).is_dir()
            if read_only:
                item["note"] = SYSTEM_NOTE
                item["also_user"] = item["app_id"] in user_ids
            return item

        res: dict[str, Any] = {
            "available": True,
            "flathub_user": flathub_user,
            "flathub_system": any(r["name"] == "flathub" for r in system_remotes),
            "remotes": {"user": user_remotes, "system": system_remotes},
            "apps": [decorate(a, False) for a in user_apps],
            "system_apps": [decorate(a, True) for a in system_apps],
            "runtimes": {"user": len(user_rt), "system": len(system_rt)},
            "nvidia": self.gl_check(user_rt, system_rt, len(user_apps) + len(system_apps), flathub_user),
            "job": self.busy_job(),
            "errors": errors,
        }
        if check_updates:
            res["updates"] = await self.check_updates()
        return res

    async def check_updates(self) -> dict[str, Any]:
        user, system = await asyncio.gather(self.updates("user"), self.updates("system"), return_exceptions=True)
        out: dict[str, Any] = {"checked_at": time.time()}
        for scope, val in (("user", user), ("system", system)):
            if isinstance(val, BaseException):
                out[scope] = []
                out[f"{scope}_error"] = getattr(val, "message", None) or str(val)
            else:
                out[scope] = val
        return out

    async def _installation_of(self, app_id: str) -> str | None:
        user, system = await asyncio.gather(self.installed("user"), self.installed("system"))
        if any(a["app_id"] == app_id for a in user):
            return "user"
        if any(a["app_id"] == app_id for a in system):
            return "system"
        return None

    async def _app_info(self, app_id: str) -> dict[str, Any] | None:
        for scope in ("user", "system"):
            for a in await self.installed(scope):
                if a["app_id"] == app_id:
                    return a
        return None

    # ---------------------------------------------------------------- Flathub

    async def _api(self, method: str, path: str, payload: Any = None) -> Any:
        timeout = aiohttp.ClientTimeout(total=20)
        connector = aiohttp.TCPConnector(ssl=self._ssl_ctx())
        try:
            async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
                async with session.request(
                    method,
                    self.api_base + path,
                    json=payload,
                    headers={"Accept": "application/json"},
                    allow_redirects=False,
                ) as resp:
                    if resp.status == 404:
                        raise FileError(404, "Not on Flathub")
                    if resp.status != 200:
                        raise FileError(502, f"Flathub answered {resp.status}")
                    return await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise FileError(502, f"Flathub is not reachable ({exc.__class__.__name__})") from exc

    @staticmethod
    def _https(value: Any) -> str:
        text = str(value or "")
        return text if text.startswith("https://") and len(text) < 2048 else ""

    async def _installed_map(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for scope in ("system", "user"):
            try:
                for a in await self.installed(scope):
                    out[a["app_id"]] = scope
            except FileError:
                pass
        return out

    async def search(self, query: str) -> dict[str, Any]:
        q = re.sub(r"[\x00-\x1f\x7f]", "", str(query or "")).strip()
        if FLATHUB_APP_URL_RE.match(q):
            return {"app": await self.details(q)}
        if not q or len(q) > MAX_QUERY:
            raise FileError(400, "Type what to look for")
        data = await self._api("POST", "/search", {"query": q})
        hits = data.get("hits") if isinstance(data, dict) else data
        installed = await self._installed_map() if self.cli.exe else {}
        out = []
        for hit in hits if isinstance(hits, list) else []:
            if not isinstance(hit, dict):
                continue
            app_id = str(hit.get("app_id") or "")
            if not APP_ID_RE.match(app_id) or len(app_id) > MAX_APP_ID:
                continue
            arches = hit.get("arches")
            if isinstance(arches, list) and arches and "x86_64" not in arches:
                continue
            out.append({
                "app_id": app_id,
                "name": str(hit.get("name") or app_id)[:200],
                "summary": str(hit.get("summary") or "")[:300],
                "icon": self._https(hit.get("icon")),
                "developer": str(hit.get("developer_name") or "")[:200],
                "verified": hit.get("verification_verified") is True,
                "installs_last_month": int(hit.get("installs_last_month") or 0),
                "category": str(hit.get("main_categories") or ""),
                "installed": installed.get(app_id),
            })
            if len(out) >= MAX_HITS:
                break
        return {"query": q, "hits": out}

    async def details(self, raw: str) -> dict[str, Any]:
        app_id = app_id_from_input(raw)
        data = await self._api("GET", "/appstream/" + quote(app_id, safe="._-"))
        if not isinstance(data, dict):
            raise FileError(502, "Unexpected answer from Flathub")
        releases = data.get("releases") if isinstance(data.get("releases"), list) else []
        urls = data.get("urls") if isinstance(data.get("urls"), dict) else {}
        installed = (await self._installed_map()).get(app_id) if self.cli.exe else None
        return {
            "app_id": app_id,
            "name": str(data.get("name") or app_id)[:200],
            "summary": str(data.get("summary") or "")[:300],
            "developer": str(data.get("developer_name") or "")[:200],
            "icon": self._https(data.get("icon")),
            "license": str(data.get("project_license") or "")[:200],
            "version": str((releases[0] or {}).get("version") or "") if releases and isinstance(releases[0], dict) else "",
            "homepage": self._https(urls.get("homepage")),
            "installed": installed,
        }

    # ---------------------------------------------------------------- writes

    async def enable_flathub(self) -> dict[str, Any]:
        async with self._write_lock:
            self._check_not_busy()
            rc, out, err = await self.cli.run(
                "remote-add", "--user", "--if-not-exists", "flathub", FLATHUB_REPO, timeout=90.0
            )
            if rc != 0:
                raise FileError(502, _last_error((out + "\n" + err).splitlines()))
        return {"ok": True, "flathub_user": True}

    def _local_file(self, root: str, rel: str) -> Path:
        _, path = self.files.resolve_safe_path(root, rel)
        if not path.is_file():
            raise FileError(404, "File not found")
        if not path.name.lower().endswith(LOCAL_SUFFIXES):
            raise FileError(400, "Pick a .flatpak or .flatpakref file")
        return path

    @staticmethod
    def flatpakref_app_id(path: Path) -> str:
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            cp.read_string(path.read_text(encoding="utf-8", errors="replace")[:65536])
            name = cp.get("Flatpak Ref", "Name")
        except (configparser.Error, OSError) as exc:
            raise FileError(400, "Not a valid .flatpakref file") from exc
        return check_app_id(name)

    async def install(
        self, app: str = "", *, root: str = "", rel: str = ""
    ) -> dict[str, Any]:
        """From Flathub (``app`` = id or flathub.org link) or a local
        ``.flatpak`` / ``.flatpakref`` (``root`` + ``rel``). Returns the job."""
        local: Path | None = None
        app_id = ""
        if root or rel:
            local = self._local_file(root, rel)
            if local.name.lower().endswith(".flatpakref"):
                app_id = self.flatpakref_app_id(local)
        else:
            app_id = app_id_from_input(app)
        async with self._write_lock:
            self._check_not_busy()
            if local is None:
                if not any(r["name"] == "flathub" for r in await self.remotes("user")):
                    raise FileError(409, "Flathub isn't set up for your user yet", {"need_flathub": True})
            if app_id:
                where = await self._installation_of(app_id)
                if where == "user":
                    raise FileError(409, "Already installed", {"installed": "user"})
                if where == "system":
                    raise FileError(409, "Already installed for all users. " + SYSTEM_NOTE, {"installed": "system"})
            needed = INSTALL_HEADROOM
            if local is not None:
                try:
                    needed += local.stat().st_size * 2
                except OSError:
                    pass
            self._check_space(needed)
            before = {a["app_id"] for a in await self.installed("user")}
            if local is None:
                args = ["install", "--user", "--noninteractive", "-y", "flathub", app_id]
                source = "flathub"
            elif local.name.lower().endswith(".flatpakref"):
                args = ["install", "--user", "--noninteractive", "-y", "--from", str(local)]
                source = "flatpakref"
            else:
                args = ["install", "--user", "--noninteractive", "-y", "--bundle", str(local)]
                source = "bundle"
            title = f"Install {app_id or (local.name if local else '')}"

            async def runner(ctx: JobContext) -> dict[str, Any]:
                await self._run_job(ctx, args)
                after = {a["app_id"] for a in await self.installed("user")}
                new = sorted(after - before)
                got = app_id or (new[0] if len(new) == 1 else "")
                ctx.update(meta={"app_id": got, "installed": new})
                return {"detail": "Installed"}

            meta = {"op": "install", "scope": "user", "app_id": app_id, "source": source}
            loc = self.files.locate(local) if local is not None else None
            return self.jobs.start(
                "flatpak_install", title, runner, meta=meta,
                root=loc[0] if loc else "", path=loc[1] if loc else "",
            )

    async def update(self, app: str = "") -> dict[str, Any]:
        """One user app (``app``), or every user app and runtime (``""``)."""
        app_id = check_app_id(app) if app else ""
        async with self._write_lock:
            self._check_not_busy()
            if app_id:
                where = await self._installation_of(app_id)
                if where == "system":
                    raise FileError(409, SYSTEM_NOTE, {"installed": "system"})
                if where is None:
                    raise FileError(404, "Not installed")
            self._check_space(UPDATE_HEADROOM)
            args = ["update", "--user", "--noninteractive", "-y"] + ([app_id] if app_id else [])

            async def runner(ctx: JobContext) -> dict[str, Any]:
                await self._run_job(ctx, args)
                return {"detail": "Up to date"}

            title = f"Update {app_id}" if app_id else "Update all Flatpaks"
            return self.jobs.start(
                "flatpak_update", title, runner, meta={"op": "update", "scope": "user", "app_id": app_id}
            )

    async def fix_gl(self) -> dict[str, Any]:
        """Install the NVIDIA GL runtime that matches the driver (user)."""
        want = gl_runtime_name(self.nvidia_driver() or "")
        if want is None:
            raise FileError(400, "No NVIDIA driver on this PC")
        async with self._write_lock:
            self._check_not_busy()
            if not any(r["name"] == "flathub" for r in await self.remotes("user")):
                raise FileError(409, "Flathub isn't set up for your user yet", {"need_flathub": True})
            have = {r["app_id"] for scope in ("user", "system") for r in await self.installed(scope, runtimes=True)}
            if want in have:
                raise FileError(409, "The NVIDIA runtime is already installed")
            self._check_space(UPDATE_HEADROOM)
            args = ["install", "--user", "--noninteractive", "-y", "flathub", want]

            async def runner(ctx: JobContext) -> dict[str, Any]:
                await self._run_job(ctx, args)
                return {"detail": "Installed"}

            return self.jobs.start(
                "flatpak_install", "Install the NVIDIA Flatpak runtime", runner,
                meta={"op": "gl_runtime", "scope": "user", "app_id": want, "source": "flathub"},
            )

    def data_size(self, app_id: str) -> int:
        """Bytes in ``~/.var/app/<id>`` (blocking: call in a thread)."""
        path = self.data_dir(app_id)
        if path.is_symlink() or not path.is_dir():
            return 0
        return FileManager._tree_size(path)

    async def uninstall(self, app: str, delete_data: bool = False, dry_run: bool = False) -> dict[str, Any]:
        """Uninstall a user app; its data in ``~/.var/app/<id>`` stays unless
        ``delete_data`` (then it goes to the Trash). ``dry_run`` only reports
        what would happen (data size for the confirm sheet)."""
        app_id = check_app_id(app)
        data = self.data_dir(app_id)
        where = await self._installation_of(app_id)
        if dry_run:
            size = await asyncio.to_thread(self.data_size, app_id)
            return {
                "app_id": app_id,
                "installed": where,
                "running": app_id in await self.running_apps(),
                "data_dir": self._grant_entry(data) or None,
                "data_exists": data.is_dir() and not data.is_symlink(),
                "data_bytes": size,
                "data_shared": where == "user" and await self._also_system(app_id),
            }
        async with self._write_lock:
            self._check_not_busy()
            if where == "system":
                raise FileError(409, SYSTEM_NOTE, {"installed": "system"})
            if where is None:
                raise FileError(404, "Not installed")
            if app_id in await self.running_apps():
                raise FileError(409, "Close the app first: it is running", {"running": True})
            if delete_data and await self._also_system(app_id):
                raise FileError(409, "The app is also installed for all users and uses the same data: data kept")
            args = ["uninstall", "--user", "--noninteractive", "-y", app_id]

            async def runner(ctx: JobContext) -> dict[str, Any]:
                await self._run_job(ctx, args)
                if not delete_data:
                    return {"detail": "Uninstalled (data kept)"}
                if app_id in await self.running_apps():
                    ctx.log("App started again: data kept")
                    return {"detail": "Uninstalled (data kept: the app was running)"}
                if data.is_symlink() or not data.is_dir():
                    return {"detail": "Uninstalled"}
                res = await asyncio.to_thread(self.files.trash, data)
                ctx.update(meta={"data_trash_id": res.get("trash_id", "")})
                return {"detail": "Uninstalled, data moved to the Trash"}

            return self.jobs.start(
                "flatpak_uninstall", f"Uninstall {app_id}", runner,
                meta={"op": "uninstall", "scope": "user", "app_id": app_id, "delete_data": bool(delete_data)},
            )

    async def _also_system(self, app_id: str) -> bool:
        try:
            return any(a["app_id"] == app_id for a in await self.installed("system"))
        except FileError:
            return False

    async def _run_job(self, ctx: JobContext, args: list[str]) -> None:
        ctx.log("$ flatpak " + " ".join(args))
        proc = await self.cli.spawn(*args)
        ctx.attach_process(proc.pid, os.path.basename(self.cli.exe or "flatpak"))
        lines: list[str] = []
        last_logged = -1
        try:
            assert proc.stdout is not None
            buf = b""
            while True:
                chunk = await proc.stdout.read(4096)
                if not chunk:
                    break
                buf += chunk
                parts = re.split(rb"[\r\n]", buf)
                buf = parts.pop()
                for raw in parts:
                    last_logged = self._handle_line(ctx, raw.decode("utf-8", "replace"), lines, last_logged)
            if buf:
                self._handle_line(ctx, buf.decode("utf-8", "replace"), lines, last_logged)
            rc = await proc.wait()
        finally:
            ctx.detach_process()
        if ctx.cancelled:
            raise JobCancelled()
        if rc != 0:
            raise FileError(502, _last_error(lines))

    @staticmethod
    def _handle_line(ctx: JobContext, line: str, lines: list[str], last_logged: int) -> int:
        text = line.rstrip()
        if not text.strip():
            return last_logged
        lines.append(text)
        del lines[:-50]
        prog = parse_progress(text)
        if prog is None:
            ctx.log(text)
            return last_logged
        step, steps, pct = prog
        verb = text.split()[0]
        label = f"{verb} {step}/{steps}" if steps > 1 else verb
        detail = f"{label}… {pct}%" if pct is not None else f"{label}…"
        ctx.update(percent=overall_percent(step, steps, pct), detail=detail)
        mark = step * 1000 + (pct or 0) // 25
        if mark != last_logged:
            ctx.log(text)
            return mark
        return last_logged

    # ------------------------------------------------------------- overrides

    def override_file(self, app_id: str) -> Path:
        return self.user_dir() / "overrides" / check_app_id(app_id)

    def _grant_entry(self, path: Path) -> dict[str, Any]:
        loc = self.files.locate(path)
        return {"root": loc[0], "path": loc[1]} if loc else {}

    async def overrides(self, app: str) -> dict[str, Any]:
        """The user's folder grants for one app (user or system install),
        plus the folders the app itself asks for (read-only)."""
        app_id = check_app_id(app)
        if await self._installation_of(app_id) is None:
            raise FileError(404, "Not installed")
        out = await self._read("override", "--user", "--show", app_id)
        grants = []
        for raw in self._filesystems(out):
            item = parse_filesystem_entry(raw)
            p = item["path"]
            full = self.home / p[2:] if p.startswith("~/") else (self.home if p == "~" else Path(p))
            item["loc"] = self._grant_entry(full) if full.is_absolute() else {}
            item["can_revoke"] = True
            grants.append(item)
        app_fs: list[str] = []
        try:
            perms = await self._read("info", "--show-permissions", app_id)
            app_fs = [parse_filesystem_entry(x)["entry"] for x in self._filesystems(perms)]
        except FileError:
            pass
        return {"app_id": app_id, "grants": grants, "app_filesystems": app_fs}

    @staticmethod
    def _filesystems(keyfile_text: str) -> list[str]:
        section = ""
        for line in keyfile_text.splitlines():
            s = line.strip()
            if s.startswith("[") and s.endswith("]"):
                section = s[1:-1]
            elif section == "Context" and s.startswith("filesystems="):
                return split_keyfile_list(s.split("=", 1)[1])
        return []

    async def grant(self, app: str, root: str, rel: str, read_only: bool = False) -> dict[str, Any]:
        app_id = check_app_id(app)
        _, target = self.files.resolve_safe_path(root, rel)
        if not target.is_dir():
            raise FileError(400, "Pick a folder")
        real = os.path.realpath(target)
        home = os.path.realpath(self.home)
        if real == "/" or os.path.commonpath([real, home]) == real:
            raise FileError(400, "Pick a folder inside Home or a drive, not Home itself")
        if any(c in real for c in (";", ":", "\n", "\r", "\\")) or len(real) > MAX_ENTRY:
            raise FileError(400, "This folder's name can't be given to a Flatpak (it has ; : or \\ in it)")
        if await self._installation_of(app_id) is None:
            raise FileError(404, "Not installed")
        entry = real + (":ro" if read_only else "")
        async with self._override_lock:
            rc, out, err = await self.cli.run("override", "--user", f"--filesystem={entry}", app_id)
            if rc != 0:
                raise FileError(502, _last_error((out + "\n" + err).splitlines()))
        return await self.overrides(app_id)

    async def revoke(self, app: str, entry: str) -> dict[str, Any]:
        """Remove one ``filesystems=`` entry from the user override file.

        ``flatpak override --nofilesystem=`` would add a ``!path`` entry next
        to the grant instead of removing it, so the one key is rewritten in
        place (everything else in the file is kept byte for byte)."""
        app_id = check_app_id(app)
        entry = str(entry or "")
        if not entry or len(entry) > MAX_ENTRY or "\n" in entry or "\r" in entry:
            raise FileError(400, "Invalid entry")
        async with self._override_lock:
            await asyncio.to_thread(self._remove_entry, self.override_file(app_id), entry)
        return await self.overrides(app_id)

    @staticmethod
    def _remove_entry(path: Path, entry: str) -> None:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise FileError(404, "No such folder grant") from None
        except OSError as exc:
            raise FileError(500, f"Cannot read the override file: {exc.strerror}") from exc
        lines = text.splitlines(keepends=True)
        section = ""
        found = False
        for i, line in enumerate(lines):
            s = line.strip()
            if s.startswith("[") and s.endswith("]"):
                section = s[1:-1]
                continue
            if section != "Context" or not s.startswith("filesystems="):
                continue
            items = split_keyfile_list(s.split("=", 1)[1])
            if entry not in items:
                break
            found = True
            items = [it for it in items if it != entry]
            nl = "\n" if line.endswith("\n") else ""
            lines[i] = ("filesystems=" + "".join(it + ";" for it in items) + nl) if items else ""
            break
        if not found:
            raise FileError(404, "No such folder grant")
        tmp = path.with_name(f".{path.name}.pocketscope-tmp")
        tmp.write_text("".join(lines), encoding="utf-8")
        os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)

    # ---------------------------------------------------------- Steam shortcut

    async def add_to_steam(self, app: str, name: str = "", clear_ld_preload: bool = False) -> dict[str, Any]:
        """A native Steam shortcut ``/usr/bin/flatpak run <app_id>``."""
        app_id = check_app_id(app)
        if self.steam is None:
            raise FileError(503, "Steam is not available")
        info = await self._app_info(app_id)
        if info is None:
            raise FileError(404, "Not installed")
        exe = self.cli.exe
        if not exe:
            raise FileError(503, "Flatpak is not installed on this PC")
        exe = os.path.realpath(exe)
        launch = f'LD_PRELOAD="" %command% run {app_id}' if clear_ld_preload else f"run {app_id}"
        res = await self.steam.add_command_shortcut(name or info.get("name") or app_id, exe, launch)
        res["app_id"] = app_id
        return res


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
    """``/api/flatpak/*``. Auth and same-origin come from the server's middleware."""
    mgr: FlatpakManager | None = getattr(server, "flatpaks", None)
    if mgr is None:
        mgr = FlatpakManager(server.files, server.jobs, steam=server.steam, logger=server.logger)
        server.flatpaks = mgr

    def handler(fn: Callable[[web.Request], Any]) -> Callable[[web.Request], Any]:
        async def wrapped(request: web.Request) -> web.StreamResponse:
            try:
                return await fn(request)
            except FileError as exc:
                return _err(exc)
            except SteamError as exc:
                return web.json_response({"error": str(exc)}, status=exc.status, headers={"Cache-Control": "no-store"})

        return wrapped

    @handler
    async def status(request: web.Request) -> web.StreamResponse:
        return _ok(await mgr.status(check_updates=request.query.get("updates") == "1"))

    @handler
    async def search(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        if body.get("app_id"):
            return _ok({"app": await mgr.details(str(body["app_id"]))})
        return _ok(await mgr.search(str(body.get("query", ""))))

    @handler
    async def enable_flathub(_request: web.Request) -> web.StreamResponse:
        return _ok(await mgr.enable_flathub())

    @handler
    async def install(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        if body.get("nvidia_runtime") is True:
            return _ok({"job": await mgr.fix_gl()}, status=202)
        job = await mgr.install(
            str(body.get("app_id", "") or ""),
            root=str(body.get("root", "") or ""),
            rel=str(body.get("path", "") or ""),
        )
        return _ok({"job": job}, status=202)

    @handler
    async def update(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        return _ok({"job": await mgr.update(str(body.get("app_id", "") or ""))}, status=202)

    @handler
    async def uninstall(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        res = await mgr.uninstall(
            str(body.get("app_id", "")),
            delete_data=body.get("delete_data") is True,
            dry_run=body.get("dry_run") is True,
        )
        return _ok(res) if body.get("dry_run") is True else _ok({"job": res}, status=202)

    @handler
    async def overrides_get(request: web.Request) -> web.StreamResponse:
        return _ok(await mgr.overrides(request.query.get("app_id", "")))

    @handler
    async def overrides_post(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        action = body.get("action")
        if action == "grant":
            return _ok(await mgr.grant(
                str(body.get("app_id", "")),
                str(body.get("root", "")),
                str(body.get("path", "")),
                read_only=body.get("read_only") is True,
            ))
        if action == "revoke":
            return _ok(await mgr.revoke(str(body.get("app_id", "")), str(body.get("entry", ""))))
        raise FileError(400, "action must be grant or revoke")

    @handler
    async def shortcut(request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        return _ok({"shortcut": await mgr.add_to_steam(
            str(body.get("app_id", "")),
            name=str(body.get("name", "") or ""),
            clear_ld_preload=body.get("clear_ld_preload") is True,
        )})

    app.router.add_get("/api/flatpak/status", status)
    app.router.add_post("/api/flatpak/search", search)
    app.router.add_post("/api/flatpak/remotes/enable-flathub", enable_flathub)
    app.router.add_post("/api/flatpak/install", install)
    app.router.add_post("/api/flatpak/update", update)
    app.router.add_post("/api/flatpak/uninstall", uninstall)
    app.router.add_get("/api/flatpak/overrides", overrides_get)
    app.router.add_post("/api/flatpak/overrides", overrides_post)
    app.router.add_post("/api/flatpak/shortcut", shortcut)
