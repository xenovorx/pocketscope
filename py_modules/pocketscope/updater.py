"""Self-update checker for PocketScope via GitHub Releases.

Follows ``github.com/<repo>/releases/latest/download/_`` redirects instead of
polling ``api.github.com`` (which has a 60 req/h anonymous rate limit), verifies
that the expected release zip asset exists, and reads ``SHA256SUMS`` when
present. Never auto-restarts.

Installing: when the user taps Update, ``prepare_install`` re-checks GitHub,
downloads the release zip itself and verifies it against ``SHA256SUMS``; only
then does the Decky QAM UI hand Decky Loader's ``utilities/install_plugin`` a
``file://`` path plus that hash. Decky uninstalls the old plugin *before* it
checks the hash, so a stale or wrong hash must never reach it: a mismatch
there would leave no PocketScope at all. A release without ``SHA256SUMS`` is
never installed from here.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp
from yarl import URL

from . import __version__
from .downloads import GuardedResolver, blocked_address, check_url, tls_context
from .files import FileError

DEFAULT_REPO = "xenovorx/pocketscope"
ASSET_PREFIX = "pocketscope"
CHECK_TTL_SECONDS = 6 * 3600
STARTUP_DELAY_SECONDS = 15.0
MAX_SUMS_BYTES = 64 * 1024
MAX_REDIRECTS = 5
REQUEST_TIMEOUT_SECONDS = 15.0
MAX_ASSET_BYTES = 64 * 1024 * 1024
DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=600, sock_connect=15, sock_read=60)
_REDIRECTS = (301, 302, 303, 307, 308)

# Plain words for the UI; the raw details go to the log only.
MSG_OFFLINE = "Couldn't reach GitHub"
MSG_NO_RELEASE = "No release published yet"
MSG_NO_ZIP = "The latest release has no PocketScope zip"
MSG_NO_SUMS = "This release has no checksum file"
MSG_BAD_HASH = "The download didn't match its checksum"
MSG_TOO_BIG = "The update file is too large"
MSG_UNEXPECTED = "Couldn't check for updates"

_TAG_RE = re.compile(r"/releases/download/([^/]+)/")
_SHA_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def parse_version(version: str) -> tuple[tuple[int, ...], int, tuple[tuple[int, int | str], ...]]:
    """Parse a semver-ish string into a comparable tuple.

    Stable releases (``is_stable == 1``) always sort higher than prereleases
    (``is_stable == 0``) sharing the same numeric core, e.g. ``0.3.0 > 0.3.0-dev.3``.
    """
    cleaned = version.strip().lstrip("vV").split("+", 1)[0]
    if "-" in cleaned:
        core_str, pre_str = cleaned.split("-", 1)
    else:
        core_str, pre_str = cleaned, ""

    core_nums: list[int] = []
    for part in core_str.split("."):
        m = re.match(r"^\d+", part.strip())
        core_nums.append(int(m.group()) if m else 0)
    if not core_nums:
        core_nums = [0]

    is_stable = 0 if pre_str else 1
    pre_parts: list[tuple[int, int | str]] = []
    if pre_str:
        for seg in re.split(r"[.-]", pre_str):
            if not seg:
                continue
            if seg.isdigit():
                pre_parts.append((0, int(seg)))
            else:
                pre_parts.append((1, seg.lower()))

    return (tuple(core_nums), is_stable, tuple(pre_parts))


def is_newer_version(latest: str, current: str) -> bool:
    """Return True if ``latest`` is strictly newer than ``current``."""
    l_core, l_stable, l_pre = parse_version(latest)
    c_core, c_stable, c_pre = parse_version(current)
    width = max(len(l_core), len(c_core))
    l_padded = l_core + (0,) * (width - len(l_core))
    c_padded = c_core + (0,) * (width - len(c_core))
    return (l_padded, l_stable, l_pre) > (c_padded, c_stable, c_pre)


def parse_sha256sums(text: str, filename: str) -> str:
    """Extract lowercase 64-hex SHA-256 digest for ``filename`` from SHA256SUMS."""
    target = os.path.basename(filename.strip())
    if not target:
        return ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA_LINE_RE.match(line)
        if not match:
            continue
        digest, raw_path = match.groups()
        candidate = os.path.basename(raw_path.strip().replace("\\", "/"))
        if candidate == target:
            return digest.lower()
    return ""


class UpdateError(Exception):
    """An update problem with a plain message for the UI and raw details for the log."""

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail or message


def _plain_error(exc: BaseException) -> tuple[str, str]:
    """Map any exception to (plain UI message, log detail)."""
    if isinstance(exc, UpdateError):
        return exc.message, exc.detail
    detail = f"{exc.__class__.__name__}: {exc}".strip()
    if isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, OSError)):
        return MSG_OFFLINE, detail
    return MSG_UNEXPECTED, detail


UpdateCallback = Callable[[dict[str, Any]], "Awaitable[Any] | None"]


class UpdateChecker:
    """Cached, rate-limit-free GitHub release checker for PocketScope."""

    def __init__(
        self,
        current_version: str = __version__,
        repo: str = DEFAULT_REPO,
        logger: logging.Logger | None = None,
        active_jobs_fn: Callable[[], int] | None = None,
        gaming_fn: Callable[[], bool] | None = None,
        base_url: str = "https://github.com",
        allow_local: bool = False,
        on_update: UpdateCallback | None = None,
    ) -> None:
        if not _REPO_RE.match(repo):
            raise ValueError(f"Invalid GitHub repository slug: {repo!r}")
        self.current_version = current_version
        self.repo = repo
        self.logger = logger or logging.getLogger("pocketscope.updater")
        self._active_jobs_fn = active_jobs_fn
        self._gaming_fn = gaming_fn
        self.base_url = base_url.rstrip("/")
        self.allow_local = allow_local
        self.on_update = on_update
        self._lock = asyncio.Lock()
        self._install_lock = asyncio.Lock()
        self._cached: dict[str, Any] | None = None
        self._cached_mono: float = 0.0
        self._notified_version = ""

    def _active_jobs(self) -> int:
        if self._active_jobs_fn is None:
            return 0
        try:
            return max(0, int(self._active_jobs_fn()))
        except Exception:
            return 0

    def _is_gaming(self) -> bool:
        if self._gaming_fn is None:
            return False
        try:
            return bool(self._gaming_fn())
        except Exception:
            return False

    def _empty_status(self, *, checked_ok: bool = False, error: str = "", checked_at: int = 0) -> dict[str, Any]:
        return {
            "current_version": self.current_version,
            "latest_version": "",
            "latest_tag": "",
            "has_update": False,
            "release_url": f"{self.base_url}/{self.repo}/releases/latest",
            "asset_name": "",
            "asset_url": "",
            "sha256": "",
            "checked_ok": checked_ok,
            "checked_at": checked_at,
            "error": error,
            "active_jobs": self._active_jobs(),
            "gaming": self._is_gaming(),
        }

    def cached_status(self) -> dict[str, Any]:
        """Return last cached check result with live job/game flags (zero I/O)."""
        base = dict(self._cached) if self._cached is not None else self._empty_status()
        base["active_jobs"] = self._active_jobs()
        base["gaming"] = self._is_gaming()
        return base

    def _validate_url(self, raw_url: str) -> URL:
        if self.allow_local:
            return URL(raw_url)
        return check_url(raw_url, blocked=blocked_address)

    def _connector(self) -> aiohttp.TCPConnector:
        ssl_ctx: Any = False if self.base_url.startswith("http://") else tls_context()
        resolver = None if self.allow_local else GuardedResolver(blocked_address)
        return aiohttp.TCPConnector(ssl=ssl_ctx, resolver=resolver)

    async def _head_with_redirects(
        self, session: aiohttp.ClientSession, url: str, headers: dict[str, str]
    ) -> int:
        current = self._validate_url(url)
        for _ in range(MAX_REDIRECTS + 1):
            async with session.head(str(current), headers=headers, allow_redirects=False) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location")
                    if not loc:
                        return resp.status
                    nxt = current.join(URL(loc))
                    current = self._validate_url(str(nxt))
                    continue
                return resp.status
        raise FileError(502, "Too many redirects checking release asset")

    async def _get_text_with_redirects(
        self, session: aiohttp.ClientSession, url: str, headers: dict[str, str], max_bytes: int
    ) -> tuple[int, str]:
        current = self._validate_url(url)
        for _ in range(MAX_REDIRECTS + 1):
            async with session.get(str(current), headers=headers, allow_redirects=False) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location")
                    if not loc:
                        return resp.status, ""
                    nxt = current.join(URL(loc))
                    current = self._validate_url(str(nxt))
                    continue
                if resp.status != 200:
                    return resp.status, ""
                raw = await resp.content.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    return 413, ""
                return 200, raw.decode("utf-8", errors="replace")
        raise FileError(502, "Too many redirects fetching SHA256SUMS")

    async def check(self, force: bool = False) -> dict[str, Any]:
        """Check GitHub Releases for a newer PocketScope build."""
        async with self._lock:
            now_mono = time.monotonic()
            if (
                not force
                and self._cached is not None
                and self._cached.get("checked_ok")
                and (now_mono - self._cached_mono) < CHECK_TTL_SECONDS
            ):
                return self.cached_status()

            headers = {"User-Agent": f"pocketscope/{self.current_version}"}
            timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
            probe_url = f"{self.base_url}/{self.repo}/releases/latest/download/_"

            try:
                self._validate_url(probe_url)
                async with aiohttp.ClientSession(connector=self._connector(), timeout=timeout) as session:
                    async with session.head(probe_url, headers=headers, allow_redirects=False) as resp:
                        if resp.status == 404:
                            raise UpdateError(MSG_NO_RELEASE, "releases/latest answered HTTP 404")
                        if resp.status not in _REDIRECTS:
                            raise UpdateError(MSG_UNEXPECTED, f"No release redirect (HTTP {resp.status})")
                        location = resp.headers.get("Location", "")

                    match = _TAG_RE.search(location)
                    if not match:
                        raise UpdateError(MSG_UNEXPECTED, f"Could not parse the release tag from {location!r}")
                    tag = match.group(1)
                    latest_version = tag.lstrip("vV")
                    asset_name = f"{ASSET_PREFIX}-{tag}.zip"
                    asset_url = f"{self.base_url}/{self.repo}/releases/download/{tag}/{asset_name}"
                    sums_url = f"{self.base_url}/{self.repo}/releases/download/{tag}/SHA256SUMS"
                    release_url = f"{self.base_url}/{self.repo}/releases/tag/{tag}"

                    asset_status = await self._head_with_redirects(session, asset_url, headers)
                    if asset_status != 200:
                        raise UpdateError(MSG_NO_ZIP, f"{asset_name}: HTTP {asset_status}")

                    sums_status, sums_text = await self._get_text_with_redirects(
                        session, sums_url, headers, MAX_SUMS_BYTES
                    )
                    sha256 = parse_sha256sums(sums_text, asset_name) if sums_status == 200 else ""

                result = {
                    "current_version": self.current_version,
                    "latest_version": latest_version,
                    "latest_tag": tag,
                    "has_update": is_newer_version(tag, self.current_version),
                    "release_url": release_url,
                    "asset_name": asset_name,
                    "asset_url": asset_url,
                    "sha256": sha256,
                    "checked_ok": True,
                    "checked_at": int(time.time()),
                    "error": "",
                    "active_jobs": self._active_jobs(),
                    "gaming": self._is_gaming(),
                }
                self._cached = dict(result)
                self._cached_mono = time.monotonic()
            except Exception as exc:  # noqa: BLE001 - never crash startup/UI on network errors
                msg, detail = _plain_error(exc)
                self.logger.warning("Update check failed: %s", detail)
                failure = self._empty_status(
                    checked_ok=False,
                    error=msg,
                    checked_at=int(time.time()),
                )
                self._cached = dict(failure)
                self._cached_mono = time.monotonic()
                return failure
        await self._notify(result)
        return result

    async def _notify(self, status: dict[str, Any]) -> None:
        """Call ``on_update`` once per newly found version (never raises)."""
        version = str(status.get("latest_version") or "")
        if not status.get("has_update") or not version or version == self._notified_version:
            return
        self._notified_version = version
        if self.on_update is None:
            return
        try:
            res = self.on_update(dict(status))
            if inspect.isawaitable(res):
                await res
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Update notification failed: %s", exc)

    # ------------------------------------------------------------ install

    @staticmethod
    def clear_downloads(dest_dir: str | os.PathLike[str]) -> None:
        """Delete leftover update zips (Decky has read them by the next start)."""
        d = Path(dest_dir)
        if not d.is_dir():
            return
        for child in d.iterdir():
            try:
                if child.is_file() or child.is_symlink():
                    child.unlink()
            except OSError:
                pass

    async def _download_verified(
        self,
        session: aiohttp.ClientSession,
        url: str,
        headers: dict[str, str],
        dest: Path,
        expected_sha: str,
    ) -> None:
        """Stream ``url`` to ``dest`` (via ``.part``), refusing oversize or hash mismatch."""
        part = dest.with_name(dest.name + ".part")
        current = self._validate_url(url)
        try:
            for _ in range(MAX_REDIRECTS + 1):
                async with session.get(str(current), headers=headers, allow_redirects=False) as resp:
                    if resp.status in _REDIRECTS:
                        loc = resp.headers.get("Location")
                        if not loc:
                            raise UpdateError(MSG_NO_ZIP, f"Redirect without Location (HTTP {resp.status})")
                        current = self._validate_url(str(current.join(URL(loc))))
                        continue
                    if resp.status != 200:
                        raise UpdateError(MSG_NO_ZIP, f"{url}: HTTP {resp.status}")
                    if (resp.content_length or 0) > MAX_ASSET_BYTES:
                        raise UpdateError(MSG_TOO_BIG, f"Content-Length {resp.content_length}")
                    digest = hashlib.sha256()
                    size = 0
                    with open(part, "wb") as fh:
                        async for chunk in resp.content.iter_chunked(64 * 1024):
                            size += len(chunk)
                            if size > MAX_ASSET_BYTES:
                                raise UpdateError(MSG_TOO_BIG, f"More than {MAX_ASSET_BYTES} bytes")
                            digest.update(chunk)
                            fh.write(chunk)
                        fh.flush()
                        os.fsync(fh.fileno())
                    got = digest.hexdigest()
                    if got != expected_sha:
                        raise UpdateError(MSG_BAD_HASH, f"SHA-256 {got} != SHA256SUMS {expected_sha}")
                    os.replace(part, dest)
                    return
            raise UpdateError(MSG_NO_ZIP, "Too many redirects downloading the release zip")
        finally:
            try:
                part.unlink()
            except FileNotFoundError:
                pass

    async def prepare_install(self, dest_dir: str | os.PathLike[str]) -> dict[str, Any]:
        """Re-check, download and verify the latest release zip for Decky to install.

        Returns ``{"ok": True, "path", "sha256", "version", "release_url"}`` or
        ``{"ok": False, "error", "release_url"}``. Nothing is left on disk on failure.
        """
        if self._install_lock.locked():
            return {"ok": False, "error": "An update is already downloading", "release_url": self._release_url()}
        async with self._install_lock:
            status = await self.check(force=True)
            release_url = status.get("release_url") or self._release_url()

            def fail(msg: str) -> dict[str, Any]:
                return {"ok": False, "error": msg, "release_url": release_url}

            if not status.get("checked_ok"):
                return fail(status.get("error") or MSG_UNEXPECTED)
            if not status.get("has_update"):
                return fail("PocketScope is already up to date")
            sha = str(status.get("sha256") or "")
            if not re.fullmatch(r"[0-9a-f]{64}", sha):
                return fail(MSG_NO_SUMS)
            if self._is_gaming():
                return fail("Close the running game first")
            if self._active_jobs():
                return fail("Wait for the running jobs to finish first")

            d = Path(dest_dir)
            asset_name = os.path.basename(str(status["asset_name"]))
            dest = d / asset_name
            try:
                d.mkdir(parents=True, exist_ok=True)
                self.clear_downloads(d)
                headers = {"User-Agent": f"pocketscope/{self.current_version}"}
                async with aiohttp.ClientSession(connector=self._connector(), timeout=DOWNLOAD_TIMEOUT) as session:
                    await self._download_verified(session, str(status["asset_url"]), headers, dest, sha)
            except Exception as exc:  # noqa: BLE001
                msg, detail = _plain_error(exc)
                self.logger.warning("Update download failed: %s", detail)
                try:
                    dest.unlink()
                except OSError:
                    pass
                return fail(msg)
            self.logger.info("Update %s downloaded and verified (%s)", status["latest_tag"], sha)
            return {
                "ok": True,
                "path": str(dest),
                "sha256": sha,
                "version": str(status["latest_version"]),
                "release_url": release_url,
            }

    def _release_url(self) -> str:
        return f"{self.base_url}/{self.repo}/releases/latest"

    def schedule_startup_check(
        self,
        tasks: set[asyncio.Task[Any]],
        delay: float = STARTUP_DELAY_SECONDS,
    ) -> asyncio.Task[Any]:
        """Run a delayed background update check once after startup."""

        async def _runner() -> None:
            await asyncio.sleep(max(0.0, delay))
            await self.check(force=False)

        task = asyncio.get_running_loop().create_task(_runner())
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task
