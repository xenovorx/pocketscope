"""Direct URL and torrent/magnet downloads, run as background jobs.

* ``download`` jobs: plain HTTP/HTTPS with aiohttp (no extra dependencies),
  an SSRF guard (no loopback, checked again on every redirect and at DNS
  time), resumable ``.pocketscope-dl-<id>.part`` files and a no-clobber
  rename at the end.
* ``torrent`` jobs: an ``aria2c`` started only while a torrent runs (RPC on
  127.0.0.1 with a random secret that only ever sits in a 0600 config file),
  a pure-Python bencode pre-check of every path and of the free space, and a
  hidden ``.pocketscope-dl-<id>/`` staging folder that is moved into place.

Both can unpack archives afterwards (``auto_extract``) and delete them once
that worked (``delete_archive``). A speed cap applies to both, lowered while a
game runs (``reaper SteamLaunch``), checked only while a download is active.
"""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

import aiohttp
from aiohttp.resolver import ThreadedResolver
from yarl import URL

from .archives import archive_kind, archive_stem, extract_archive, validate_member_path, verify_staging_tree
from .auth import SettingsStore
from .files import FileError, FileManager
from .jobs import JobCancelled, JobContext, JobManager, _pid_matches, kill_process_group

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
MAX_REDIRECTS = 10
MAX_URL_LEN = 8192
CHUNK = 64 * 1024
SPACE_CHECK_EVERY = 64 * 1024 * 1024
MAX_TORRENT_BYTES = 8 * 1024 * 1024
MAX_TORRENT_FILES = 100_000
PART_PREFIX = ".pocketscope-dl-"
REPORT_INTERVAL = 0.25
GAME_CHECK_INTERVAL = 5.0
ARIA2_POLL = 1.0
ARIA2_IDLE_SHUTDOWN = 60.0
ARIA2_START_TIMEOUT = 5.0
ARIA2_STOP_BUDGET = 2.0
EXTRACT_MODES = ("", "folder", "here")
DOWNLOAD_KINDS = ("download", "torrent")
RESUMABLE_STATUSES = ("paused", "interrupted", "error")

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_HASH_TORRENT_RE = re.compile(r"^[0-9a-f]{40}\.torrent$")
# Distro CA bundles (Arch/SteamOS, Debian, Fedora, openSUSE). Decky's frozen
# Python has no usable default CA path, so HTTPS needs one named explicitly.
CA_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/ssl/cert.pem",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/ca-bundle.pem",
)


def ca_bundle() -> str | None:
    """System CA bundle, else the ``certifi`` one Decky ships with aiohttp."""
    for path in CA_BUNDLES:
        if os.path.isfile(path):
            return path
    try:
        import certifi  # noqa: PLC0415 - optional

        return certifi.where()
    except Exception:  # noqa: BLE001
        return None


def tls_context() -> ssl.SSLContext:
    bundle = ca_bundle()
    ctx = ssl.create_default_context(cafile=bundle) if bundle else ssl.create_default_context()
    return ctx
_RAR_PART_RE = re.compile(r"\.part0*(\d+)\.rar$", re.I)


# --------------------------------------------------------------------- bencode


class BencodeError(ValueError):
    pass


def bdecode(data: bytes) -> tuple[Any, tuple[int, int] | None]:
    """Decode bencoded ``data``. Returns ``(value, info_span)`` where
    ``info_span`` is the byte range of the top-level ``info`` value (for the
    info hash)."""
    info_span: list[tuple[int, int]] = []

    def parse(i: int, depth: int) -> tuple[Any, int]:
        if depth > 32:
            raise BencodeError("nested too deeply")
        if i >= len(data):
            raise BencodeError("truncated")
        c = data[i : i + 1]
        if c == b"i":
            end = data.index(b"e", i)
            raw = data[i + 1 : end]
            if not re.fullmatch(rb"-?\d+", raw):
                raise BencodeError("bad integer")
            return int(raw), end + 1
        if c == b"l":
            i += 1
            out: list[Any] = []
            while data[i : i + 1] != b"e":
                val, i = parse(i, depth + 1)
                out.append(val)
            return out, i + 1
        if c == b"d":
            i += 1
            d: dict[bytes, Any] = {}
            while data[i : i + 1] != b"e":
                key, i = parse(i, depth + 1)
                if not isinstance(key, bytes):
                    raise BencodeError("dict key is not a string")
                start = i
                val, i = parse(i, depth + 1)
                if depth == 0 and key == b"info":
                    info_span.append((start, i))
                d[key] = val
            return d, i + 1
        if c.isdigit():
            colon = data.index(b":", i)
            length = int(data[i:colon])
            start = colon + 1
            if start + length > len(data):
                raise BencodeError("truncated string")
            return data[start : start + length], start + length
        raise BencodeError(f"unexpected byte {c!r} at {i}")

    try:
        value, end = parse(0, 0)
    except (ValueError, IndexError) as exc:
        raise BencodeError(str(exc) or "invalid bencode") from exc
    if end != len(data):
        raise BencodeError("trailing data")
    return value, (info_span[0] if info_span else None)


def _text(d: dict[bytes, Any], key: bytes) -> str | None:
    val = d.get(key + b".utf-8", d.get(key))
    if isinstance(val, bytes):
        return val.decode("utf-8", "replace")
    return None


def inspect_torrent(data: bytes) -> dict[str, Any]:
    """Parse a .torrent, validate every path, list its files.

    ``files[].index`` is aria2's 1-based ``--select-file`` index (BEP 47
    padding files keep their index but are not listed).
    """
    if len(data) > MAX_TORRENT_BYTES:
        raise FileError(413, "Torrent file is too large")
    try:
        meta, span = bdecode(data)
    except BencodeError as exc:
        raise FileError(400, f"Not a valid .torrent file ({exc})") from exc
    info = meta.get(b"info") if isinstance(meta, dict) else None
    if not isinstance(info, dict) or span is None:
        raise FileError(400, "Not a valid .torrent file (no info dictionary)")
    name = _text(info, b"name")
    if not name:
        raise FileError(400, "Torrent has no name")
    FileManager.validate_name(name)
    validate_member_path(name)
    files: list[dict[str, Any]] = []
    if isinstance(info.get(b"files"), list):
        entries = info[b"files"]
        if len(entries) > MAX_TORRENT_FILES:
            raise FileError(400, "Torrent lists too many files")
        for idx, entry in enumerate(entries, start=1):
            if not isinstance(entry, dict):
                raise FileError(400, "Torrent file entry is invalid")
            raw_path = entry.get(b"path.utf-8", entry.get(b"path"))
            if not isinstance(raw_path, list) or not raw_path or not all(isinstance(p, bytes) for p in raw_path):
                raise FileError(400, "Torrent file entry has no path")
            segs = [p.decode("utf-8", "replace") for p in raw_path]
            for seg in segs:
                if seg in {"", ".", ".."} or "/" in seg or "\\" in seg or "\x00" in seg:
                    raise FileError(400, f"Torrent contains an unsafe path: {'/'.join(segs)}")
            rel = validate_member_path(f"{name}/{'/'.join(segs)}")
            size = entry.get(b"length")
            if not isinstance(size, int) or size < 0:
                raise FileError(400, "Torrent file entry has no size")
            attr = entry.get(b"attr", b"")
            if isinstance(attr, bytes) and b"p" in attr:
                continue  # BEP 47 padding file
            files.append({"index": idx, "path": str(rel), "size": size})
    elif isinstance(info.get(b"length"), int):
        files.append({"index": 1, "path": name, "size": max(0, info[b"length"])})
    else:
        raise FileError(400, "Version 2-only torrents are not supported")
    return {
        "name": name,
        "info_hash": hashlib.sha1(data[span[0] : span[1]]).hexdigest(),
        "files": files,
        "total_size": sum(f["size"] for f in files),
    }


def parse_selection(select: Any, files: list[dict[str, Any]]) -> list[int]:
    """Validate the chosen file indices (empty / None = all)."""
    if select in (None, "", []):
        return []
    if not isinstance(select, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in select):
        raise FileError(400, "select must be a list of file indices")
    valid = {f["index"] for f in files}
    chosen = sorted(set(select))
    if not chosen or any(i not in valid for i in chosen):
        raise FileError(400, "Unknown file index in selection")
    return [] if len(chosen) == len(valid) else chosen


def selected_progress(st: dict[str, Any]) -> tuple[int, int]:
    """(total, done) bytes of the *selected* files. With ``--select-file``
    aria2's ``totalLength`` is still the whole torrent, while only the chosen
    files are fetched, so it would never reach 100 %."""
    files = st.get("files") or []
    chosen = [f for f in files if f.get("selected") == "true" and "length" in f]
    if chosen:
        return (sum(int(f.get("length") or 0) for f in chosen),
                sum(int(f.get("completedLength") or 0) for f in chosen))
    return int(st.get("totalLength") or 0), int(st.get("completedLength") or 0)


def magnet_name(magnet: str) -> str:
    m = re.search(r"[?&]dn=([^&]+)", magnet)
    if m:
        name = unquote(m.group(1).replace("+", " ")).strip()
        if name:
            return name[:120]
    h = re.search(r"xt=urn:btih:([A-Za-z0-9]+)", magnet, re.I)
    return h.group(1)[:40] if h else "magnet"


def check_magnet(magnet: str) -> str:
    magnet = magnet.strip()
    if len(magnet) > MAX_URL_LEN or not magnet.lower().startswith("magnet:?"):
        raise FileError(400, "Not a magnet link")
    if not re.search(r"xt=urn:bt(ih|mh):", magnet, re.I):
        raise FileError(400, "Magnet link has no BitTorrent hash (xt=urn:btih:…)")
    if _CTRL_RE.search(magnet):
        raise FileError(400, "Magnet link contains control characters")
    return magnet


# ------------------------------------------------------------------ SSRF guard


def blocked_address(ip: str) -> bool:
    """Loopback / unspecified addresses (the console's own services)."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback or addr.is_unspecified


class GuardedResolver(ThreadedResolver):
    """DNS resolver that drops blocked addresses, so a name that resolves to
    127.0.0.1 (or rebinds to it later) can never be connected to."""

    def __init__(self, blocked: Callable[[str], bool]) -> None:
        super().__init__()
        self._blocked = blocked

    async def resolve(self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET) -> list[dict[str, Any]]:  # type: ignore[override]
        results = await super().resolve(host, port, family)
        allowed = [r for r in results if not self._blocked(str(r.get("host", "")))]
        if not allowed:
            raise OSError(errno.EACCES, f"{host} resolves to a blocked (loopback) address")
        return allowed


def check_url(raw: str | URL, blocked: Callable[[str], bool] = blocked_address) -> URL:
    """Allow only absolute http(s) URLs whose host isn't loopback."""
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw or len(raw) > MAX_URL_LEN or _CTRL_RE.search(raw):
            raise FileError(400, "Invalid URL")
        try:
            url = URL(raw)
        except (ValueError, TypeError) as exc:
            raise FileError(400, "Invalid URL") from exc
    else:
        url = raw
    if url.scheme not in ("http", "https"):
        raise FileError(400, "Only http:// and https:// URLs can be downloaded")
    host = (url.host or "").rstrip(".").lower()
    if not host:
        raise FileError(400, "URL has no host")
    if host == "localhost" or host.endswith(".localhost"):
        raise FileError(403, "Downloads from this console itself (localhost) are blocked")
    try:
        ipaddress.ip_address(host.strip("[]").split("%", 1)[0])
        is_ip = True
    except ValueError:
        is_ip = False
    if is_ip and blocked(host.strip("[]")):
        raise FileError(403, "Downloads from this console itself (loopback) are blocked")
    return url


# ------------------------------------------------------------------- helpers


class RateLimiter:
    """Shared byte-rate cap (virtual-clock token bucket); 0 = unlimited."""

    def __init__(self) -> None:
        self.limit_bps = 0
        self._next = 0.0

    async def consume(self, n: int) -> None:
        if self.limit_bps <= 0:
            return
        now = time.monotonic()
        start = max(now - 0.5, self._next)  # at most 0.5 s of burst credit
        self._next = start + n / self.limit_bps
        delay = self._next - now
        if delay > 0:
            await asyncio.sleep(delay)


def game_running(proc_dir: str = "/proc") -> bool:
    """True while Steam runs a game (its ``reaper … SteamLaunch`` wrapper)."""
    try:
        pids = [p for p in os.listdir(proc_dir) if p.isdigit()]
    except OSError:
        return False
    for pid in pids:
        try:
            with open(f"{proc_dir}/{pid}/cmdline", "rb") as fh:
                raw = fh.read(4096)
        except OSError:
            continue
        if b"SteamLaunch" in raw and os.path.basename(raw.split(b"\x00", 1)[0]) == b"reaper":
            return True
    return False


def safe_filename(name: str, fallback: str = "download") -> str:
    """A single safe file name (no paths, control chars or staging prefix)."""
    name = _CTRL_RE.sub("", os.path.basename(str(name).replace("\\", "/"))).strip()
    name = name.lstrip(".") if name.startswith(PART_PREFIX) else name
    if not name or name in {".", ".."}:
        name = fallback
    encoded = name.encode("utf-8")
    if len(encoded) > 200:
        stem, ext = split_name(name)
        keep = 200 - len(ext.encode("utf-8"))
        name = stem.encode("utf-8")[: max(1, keep)].decode("utf-8", "ignore") + ext
    return FileManager.validate_name(name)


def split_name(name: str) -> tuple[str, str]:
    """(stem, extension) keeping compound archive suffixes (``.tar.gz``)."""
    stem = archive_stem(name) if archive_kind(name) else ""
    if stem and stem != "extracted" and name.startswith(stem):
        return stem, name[len(stem) :]
    root, ext = os.path.splitext(name)
    if not root:
        return name, ""
    return root, ext


def unique_name(parent: Path, name: str) -> str:
    """``name`` or ``name (2).ext``, ``name (3).ext``… whichever is free."""
    if not (parent / name).exists() and not (parent / name).is_symlink():
        return name
    stem, ext = split_name(name)
    idx = 2
    while True:
        cand = f"{stem} ({idx}){ext}"
        if not (parent / cand).exists() and not (parent / cand).is_symlink():
            return cand
        idx += 1


def place_no_clobber(src: Path, parent: Path, name: str) -> Path:
    """Move ``src`` to ``parent/<unique name>`` without ever overwriting."""
    for _ in range(100):
        dest = parent / unique_name(parent, name)
        if src.is_dir() and not src.is_symlink():
            try:
                os.mkdir(dest)  # reserves the name; fails if it appeared meanwhile
            except FileExistsError:
                continue
            try:
                os.rename(src, dest)  # replaces only our own empty folder
            except OSError:
                os.rmdir(dest)
                raise
            return dest
        try:
            os.link(src, dest, follow_symlinks=False)  # fails if dest appeared meanwhile
        except FileExistsError:
            continue
        except OSError:
            # No hard links (exFAT, FAT): plain rename after the check above.
            if dest.exists():
                continue
            os.replace(src, dest)
            return dest
        os.unlink(src)
        return dest
    raise FileError(409, f"Could not find a free name for {name}")


def _hardlink_tree(src: Path, dest: Path) -> None:
    """Mirror ``src`` at ``dest`` with hard links (seeding keeps ``src``)."""
    if src.is_dir():
        dest.mkdir()
        for child in src.iterdir():
            _hardlink_tree(child, dest / child.name)
    else:
        os.link(src, dest, follow_symlinks=False)


def _later_rar_volume(name: str) -> bool:
    m = _RAR_PART_RE.search(name)
    return bool(m and int(m.group(1)) > 1)


def _archive_volumes(path: Path) -> list[Path]:
    """The archive plus its other ``.partN.rar`` volumes."""
    m = _RAR_PART_RE.search(path.name)
    if not m:
        return [path]
    base = path.name[: m.start()]
    pat = re.compile(re.escape(base) + r"\.part0*\d+\.rar$", re.I)
    return [p for p in path.parent.iterdir() if pat.fullmatch(p.name) or p == path]


def _remove_staging(path: str | os.PathLike[str]) -> None:
    p = Path(path)
    if not p.name.startswith(PART_PREFIX) or p.is_symlink():
        return
    if p.is_dir():
        shutil.rmtree(p, ignore_errors=True)
    elif p.exists():
        try:
            p.unlink()
        except OSError:
            pass


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ---------------------------------------------------------------------- aria2


class Aria2Error(Exception):
    pass


class Aria2Daemon:
    """One ``aria2c --enable-rpc`` process, started on demand."""

    def __init__(
        self,
        state_dir: Path,
        find_binary: Callable[[], str | None],
        logger: logging.Logger,
        limit_kbps: Callable[[], int] = lambda: 0,
    ) -> None:
        # Private folder: the session lists torrents and magnets (tracker
        # passkeys), the conf briefly holds the RPC secret.
        self.base = Path(state_dir)
        self.dir = self.base / "aria2"
        self.session = self.dir / "session"
        self.conf = self.dir / "aria2.conf"
        self.pidfile = self.dir / "aria2.pid"
        self.logfile = self.dir / "aria2.log"
        self.find_binary = find_binary
        self.logger = logger
        self.limit_kbps = limit_kbps
        self.proc: subprocess.Popen[bytes] | None = None
        self.port = 0
        self.secret = ""
        self._http: aiohttp.ClientSession | None = None
        self._lock = asyncio.Lock()
        self._req = 0
        self.on_started: Callable[[], Any] | None = None
        self._cleanup_stale()

    def _ensure_dir(self) -> None:
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)

    def _cleanup_stale(self) -> None:
        """Stop an aria2c left by an instance that was SIGKILLed (also one
        from 0.2.0-dev.2's first layout, whose files sat in the settings dir)."""
        legacy = {name: self.base / name for name in ("aria2.pid", "aria2.session", "aria2.conf", "aria2.log")}
        for pidfile, session in ((self.pidfile, self.session), (legacy["aria2.pid"], legacy["aria2.session"])):
            try:
                pid = int(pidfile.read_text().strip() or 0)
            except (OSError, ValueError):
                pid = 0
            if pid and _pid_matches(pid, "aria2c"):
                try:
                    cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
                except OSError:
                    cmdline = b""
                if str(session).encode() in cmdline:
                    kill_process_group(pid, signal.SIGTERM)
                    self.logger.info("Stopped a stale aria2c (pid %s)", pid)
        for path in (self.pidfile, self.conf, *legacy.values()):
            try:
                path.unlink()  # the conf holds an old RPC secret
            except OSError:
                pass

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _write_conf(self) -> None:
        opts = {
            "enable-rpc": "true",
            "rpc-listen-all": "false",
            "rpc-listen-port": str(self.port),
            "rpc-secret": self.secret,
            "rpc-allow-origin-all": "false",
            "rpc-max-request-size": "16M",
            "dir": str(self.dir / "aria2-default"),
            "pause": "true",  # restored session entries wait for their job's Resume
            "continue": "true",
            "file-allocation": "none",
            "seed-time": "0",
            "bt-detach-seed-only": "true",
            "bt-remove-unselected-file": "true",
            "bt-save-metadata": "false",
            "follow-torrent": "true",
            "rpc-save-upload-metadata": "false",
            "auto-file-renaming": "false",
            "allow-overwrite": "false",
            "check-certificate": "true",
            "max-concurrent-downloads": "5",
            "save-session-interval": "30",
            "auto-save-interval": "30",
            "summary-interval": "0",
            "console-log-level": "warn",
            "disk-cache": "16M",
            "max-overall-download-limit": f"{max(0, int(self.limit_kbps()))}K",
        }
        bundle = ca_bundle()
        if bundle:
            opts["ca-certificate"] = bundle
        if self.session.is_file() and self.session.stat().st_size > 0:
            opts["input-file"] = str(self.session)
        self._ensure_dir()
        fd = os.open(self.conf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.writelines(f"{k}={v}\n" for k, v in opts.items())
        os.chmod(self.conf, 0o600)

    async def ensure_running(self) -> None:
        async with self._lock:
            if self.running:
                return
            exe = self.find_binary()
            if not exe:
                raise FileError(
                    501,
                    "aria2c is not installed: put a static aria2c in the plugin's bin/ folder "
                    "or install the aria2 package",
                )
            self.port = _free_port()
            self.secret = secrets.token_hex(24)
            self._write_conf()
            argv = [
                exe,
                f"--conf-path={self.conf}",
                f"--save-session={self.session}",
                f"--stop-with-process={os.getpid()}",
            ]
            fd = os.open(self.logfile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                self.proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=fd,
                    stderr=fd,
                    start_new_session=True,
                    cwd=str(self.dir),
                )
            except OSError as exc:
                raise FileError(500, f"aria2c failed to start: {exc}") from exc
            finally:
                os.close(fd)
            try:
                self.pidfile.write_text(f"{self.proc.pid}\n")
            except OSError:
                pass
            deadline = time.monotonic() + ARIA2_START_TIMEOUT
            while True:
                if self.proc.poll() is not None:
                    self._forget()
                    raise FileError(500, f"aria2c exited at start: {self._log_tail()}")
                try:
                    await self.call("aria2.getVersion", timeout=1.0)
                    break
                except (Aria2Error, aiohttp.ClientError, asyncio.TimeoutError, OSError):
                    if time.monotonic() > deadline:
                        self._kill()
                        raise FileError(500, "aria2c did not answer on its RPC port")
                    await asyncio.sleep(0.1)
            try:
                self.conf.unlink()  # the secret now lives only in memory
            except OSError:
                pass
            self.logger.info("aria2c started (pid %s, RPC 127.0.0.1:%s)", self.proc.pid, self.port)
            if self.on_started is not None:
                await self.on_started()

    def _log_tail(self) -> str:
        try:
            text = self.logfile.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "no output"
        return " | ".join(text.strip().splitlines()[-3:])[-400:] or "no output"

    async def call(self, method: str, *params: Any, timeout: float = 10.0) -> Any:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
        self._req += 1
        payload = {"jsonrpc": "2.0", "id": str(self._req), "method": method, "params": [f"token:{self.secret}", *params]}
        async with self._http.post(
            f"http://127.0.0.1:{self.port}/jsonrpc",
            json=payload,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            data = await resp.json(content_type=None)
        if isinstance(data, dict) and data.get("error"):
            err = data["error"]
            raise Aria2Error(str(err.get("message") if isinstance(err, dict) else err))
        return data.get("result") if isinstance(data, dict) else None

    def _rpc_sync(self, method: str, timeout: float) -> None:
        body = json.dumps(
            {"jsonrpc": "2.0", "id": "sync", "method": method, "params": [f"token:{self.secret}"]}
        ).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/jsonrpc",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed loopback URL
            resp.read()

    def shutdown_now(self, budget: float = ARIA2_STOP_BUDGET) -> None:
        """Synchronous, bounded stop for plugin unload (no awaits).

        Save the session over RPC, then SIGTERM (aria2 writes the session and
        its ``.aria2`` control files on the way out), a second SIGTERM to
        force it if it is still announcing to trackers, and SIGKILL only once
        ``budget`` seconds are used up.
        """
        proc = self.proc
        if proc is None or proc.poll() is not None:
            self._forget()
            return
        deadline = time.monotonic() + budget
        try:
            self._rpc_sync("aria2.saveSession", timeout=min(0.5, budget / 3))
        except Exception as exc:  # noqa: BLE001 - best effort, the SIGTERM also saves
            self.logger.debug("aria2 saveSession at unload failed: %s", exc)
        signals_sent = 0
        while proc.poll() is None:
            now = time.monotonic()
            if now >= deadline:
                kill_process_group(proc.pid, signal.SIGKILL)
                self.logger.warning("aria2c needed SIGKILL at unload")
                try:
                    proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
                break
            if signals_sent == 0 or (signals_sent == 1 and deadline - now < budget / 2):
                try:
                    proc.send_signal(signal.SIGTERM)
                except OSError:
                    pass
                signals_sent += 1
            try:
                proc.wait(timeout=min(0.05, max(0.0, deadline - now)))
            except subprocess.TimeoutExpired:
                pass
        self.logger.info("aria2c stopped at unload (exit %s)", proc.returncode)
        self._forget()

    async def stop(self) -> None:
        """Graceful stop when idle."""
        proc = self.proc
        if proc is None:
            return
        if proc.poll() is None:
            try:
                await self.call("aria2.saveSession", timeout=2.0)
                await self.call("aria2.shutdown", timeout=2.0)
            except Exception:  # noqa: BLE001
                proc.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(asyncio.to_thread(proc.wait), timeout=5.0)
            except asyncio.TimeoutError:
                self._kill()
        self.logger.info("aria2c stopped (idle)")
        self._forget()
        await self.close_http()

    def _kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            kill_process_group(self.proc.pid, signal.SIGKILL)
            try:
                self.proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        self._forget()

    def _forget(self) -> None:
        self.proc = None
        for path in (self.pidfile, self.conf):
            try:
                path.unlink()
            except OSError:
                pass

    async def close_http(self) -> None:
        if self._http is not None and not self._http.closed:
            await self._http.close()
        self._http = None


# ------------------------------------------------------------------- manager


class DownloadManager:
    """Starts, pauses and resumes ``download`` / ``torrent`` jobs."""

    def __init__(
        self,
        files: FileManager,
        jobs: JobManager,
        settings: SettingsStore,
        *,
        plugin_dir: Path | None = None,
        logger: logging.Logger | None = None,
        blocked: Callable[[str], bool] = blocked_address,
        aria2_binary: str | None = None,
        game_check: Callable[[], bool] = game_running,
    ) -> None:
        self.files = files
        self.jobs = jobs
        self.settings = settings
        self.plugin_dir = Path(plugin_dir) if plugin_dir else None
        self.logger = logger or logging.getLogger("pocketscope")
        self.blocked = blocked
        self._aria2_binary = aria2_binary
        self.game_check = game_check
        self.state_dir = Path(settings.dir)
        self.torrent_dir = self.state_dir / "torrents"
        self.limiter = RateLimiter()
        self.gaming = False
        self._running: set[str] = set()
        self._torrent_running: set[str] = set()
        self._game_task: asyncio.Task[None] | None = None
        self._idle_handle: asyncio.TimerHandle | None = None
        self._bg: set[asyncio.Task[Any]] = set()
        self.aria2 = Aria2Daemon(self.state_dir, self.find_aria2c, self.logger, self.effective_limit_kbps)
        self.aria2.on_started = self._reconcile_aria2
        for kind in DOWNLOAD_KINDS:
            self.jobs.removers[kind] = self._discard
        self._drop_stale_seeds()
        self.apply_limits()

    # ---------------------------------------------------------------- limits

    def effective_limit_kbps(self) -> int:
        data = self.settings.data
        limit = int(data.get("speed_limit_kbps") or 0)
        if self.gaming and data.get("throttle_while_gaming", True):
            cap = int(data.get("throttle_limit_kbps") or 0)
            if cap > 0:
                limit = cap if limit <= 0 else min(limit, cap)
        return max(0, limit)

    def apply_limits(self) -> None:
        kbps = self.effective_limit_kbps()
        self.limiter.limit_bps = kbps * 1024
        if self.aria2.running:
            self._spawn(self._aria2_limit(kbps))

    async def _aria2_limit(self, kbps: int) -> None:
        try:
            await self.aria2.call("aria2.changeGlobalOption", {"max-overall-download-limit": f"{kbps}K"})
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("aria2 speed limit not applied: %s", exc)

    def settings_changed(self) -> None:
        if not self.settings.data.get("throttle_while_gaming", True):
            self.gaming = False
        self._update_game_watch()
        self.apply_limits()

    def _update_game_watch(self) -> None:
        want = bool(self._running) and bool(self.settings.data.get("throttle_while_gaming", True))
        if want and (self._game_task is None or self._game_task.done()):
            self._game_task = asyncio.get_running_loop().create_task(self._watch_games())
        elif not want and self._game_task is not None:
            self._game_task.cancel()
            self._game_task = None
            if self.gaming:
                self.gaming = False
                self.apply_limits()

    async def _watch_games(self) -> None:
        """Runs only while a download is active: no polling when idle."""
        try:
            while True:
                gaming = await asyncio.to_thread(self.game_check)
                if gaming != self.gaming:
                    self.gaming = gaming
                    self.logger.info("Game %s: download cap now %s KB/s", "running" if gaming else "closed",
                                     self.effective_limit_kbps() or "unlimited")
                    self.apply_limits()
                await asyncio.sleep(GAME_CHECK_INTERVAL)
        except asyncio.CancelledError:
            pass

    # --------------------------------------------------------------- helpers

    def find_aria2c(self) -> str | None:
        if self._aria2_binary:
            return self._aria2_binary
        candidates = []
        if self.plugin_dir is not None:
            candidates.append(self.plugin_dir / "bin" / "aria2c")
        candidates.append(self.state_dir / "bin" / "aria2c")
        candidates.append(Path.home() / ".local" / "bin" / "aria2c")
        for cand in candidates:
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        return shutil.which("aria2c")

    def status(self) -> dict[str, Any]:
        return {
            "aria2c": bool(self.find_aria2c()),
            "aria2_running": self.aria2.running,
            "gaming": self.gaming,
            "limit_kbps": self.effective_limit_kbps(),
        }

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    def _dest_dir(self, root_id: str, rel_dir: str) -> tuple[Path, Path]:
        root_real, dest = self.files.resolve_safe_path(root_id, rel_dir)
        if not dest.is_dir():
            raise FileError(400, "Download folder is not a directory")
        self.files.check_not_moving_into(dest)
        return root_real, dest

    @staticmethod
    def _rel(root_real: Path, p: Path) -> str:
        rel = os.path.relpath(p, root_real)
        return "" if rel == "." else rel

    @staticmethod
    def _options(auto_extract: Any, delete_archive: Any) -> tuple[str, bool]:
        mode = str(auto_extract or "")
        if mode not in EXTRACT_MODES:
            raise FileError(400, "auto_extract must be '', 'folder' or 'here'")
        return mode, bool(delete_archive) and bool(mode)

    def _discard(self, job: dict[str, Any]) -> None:
        """Remover hook: throw away partial data of a removed/pruned job."""
        for p in job.get("_partial") or []:
            _remove_staging(p)
        seed_dir = job.get("_seed_dir")
        if isinstance(seed_dir, str):
            _remove_staging(seed_dir)
        tfile = job.get("_torrent_file")
        if isinstance(tfile, str) and Path(tfile).parent == self.torrent_dir:
            try:
                Path(tfile).unlink()
            except OSError:
                pass
        gid = job.get("_gid") or job.get("_seed_gid")
        if gid and self.aria2.running:
            self._spawn(self._aria2_forget(str(gid)))

    async def _aria2_forget(self, gid: str) -> None:
        for method in ("aria2.forceRemove", "aria2.removeDownloadResult"):
            try:
                await self.aria2.call(method, gid)
            except Exception:  # noqa: BLE001 - already gone is fine
                pass

    def _drop_stale_seeds(self) -> None:
        """Seeding ends when PocketScope stops; its hidden copy goes too."""
        for job in self.jobs.raw_jobs():
            seed_dir = job.pop("_seed_dir", None)
            job.pop("_seed_gid", None)
            if isinstance(seed_dir, str):
                _remove_staging(seed_dir)
                meta = job.get("meta") or {}
                meta.pop("seeding", None)

    def _begin(self, job_id: str, torrent: bool) -> None:
        self._running.add(job_id)
        if torrent:
            self._torrent_running.add(job_id)
            if self._idle_handle is not None:
                self._idle_handle.cancel()
                self._idle_handle = None
        self._update_game_watch()

    def _end(self, job_id: str) -> None:
        self._running.discard(job_id)
        if job_id in self._torrent_running:
            self._torrent_running.discard(job_id)
            self._schedule_idle_check()
        self._update_game_watch()

    def _schedule_idle_check(self) -> None:
        if self._idle_handle is not None or not self.aria2.running or self.jobs.shutting_down:
            return
        loop = asyncio.get_running_loop()
        self._idle_handle = loop.call_later(ARIA2_IDLE_SHUTDOWN, lambda: self._spawn(self._idle_check()))

    async def _idle_check(self) -> None:
        """Stop aria2c ~60 s after the last torrent; finish seeds."""
        self._idle_handle = None
        if not self.aria2.running or self._torrent_running:
            return
        seeding = False
        for job in list(self.jobs.raw_jobs()):
            gid = job.get("_seed_gid")
            if not gid:
                continue
            try:
                st = await self.aria2.call("aria2.tellStatus", gid, ["status"])
                done = st.get("status") != "active"
            except Exception:  # noqa: BLE001
                done = True
            if done:
                await self._aria2_forget(str(gid))
                _remove_staging(str(job.pop("_seed_dir", "")))
                job.pop("_seed_gid", None)
                self.jobs.update(job["id"], meta={"seeding": False})
            else:
                seeding = True
        if seeding:
            self._schedule_idle_check()
            return
        try:
            active = await self.aria2.call("aria2.tellActive", ["gid"])
        except Exception:  # noqa: BLE001
            active = []
        if active:
            self._schedule_idle_check()
            return
        await self.aria2.stop()

    async def _reconcile_aria2(self) -> None:
        """After a start with a restored session: drop entries no job owns."""
        owned = {
            str(j.get("_gid") or j.get("_seed_gid"))
            for j in self.jobs.raw_jobs()
            if j.get("kind") == "torrent" and (j.get("_gid") or j.get("_seed_gid"))
        }
        try:
            waiting = await self.aria2.call("aria2.tellWaiting", 0, 1000, ["gid"])
        except Exception:  # noqa: BLE001
            return
        for entry in waiting or []:
            gid = entry.get("gid")
            if gid and gid not in owned:
                await self._aria2_forget(gid)

    # ------------------------------------------------------------ job runner

    def _make_runner(self, job_id: str) -> Callable[[JobContext], Any]:
        async def runner(ctx: JobContext) -> dict[str, Any]:
            job = self.jobs.raw(job_id)
            assert job is not None
            torrent = job.get("kind") == "torrent"
            self._begin(job_id, torrent)
            try:
                if torrent:
                    placed = await self._torrent_body(ctx, job)
                else:
                    placed = await self._http_body(ctx, job)
            except BaseException:
                if ctx.stopping_for_good:
                    self._discard_partial(job)
                raise
            finally:
                self._end(job_id)
            job.pop("_partial", None)
            ctx.update(meta={"resumable": False, "pausable": False})
            return await self._after_download(ctx, job, placed)

        return runner

    def _discard_partial(self, job: dict[str, Any]) -> None:
        for p in job.pop("_partial", None) or []:
            _remove_staging(p)
        self.jobs.update(job["id"], meta={"resumable": False})

    async def _after_download(self, ctx: JobContext, job: dict[str, Any], placed: list[Path]) -> dict[str, Any]:
        meta = job.get("meta") or {}
        mode = str(meta.get("auto_extract") or "")
        delete = bool(meta.get("delete_archive"))
        root_real, dest = self._dest_dir(job["root"], job["target"])
        names = ", ".join(p.name for p in placed[:3]) + (" …" if len(placed) > 3 else "")
        detail = f"→ {names}"
        target = job["target"]
        if len(placed) == 1 and placed[0].is_file() and not mode:
            # "Open folder" lands next to the file.
            target = self._rel(root_real, placed[0].parent)
        archives: list[Path] = []
        extracted: list[Path] = []
        if mode:
            for p in placed:
                if p.is_dir():
                    for sub in sorted(p.rglob("*")):
                        if sub.is_file() and not sub.is_symlink() and archive_kind(sub.name) and not _later_rar_volume(sub.name):
                            archives.append(sub)
                elif archive_kind(p.name) and not _later_rar_volume(p.name):
                    archives.append(p)
            done: list[str] = []
            for idx, arc in enumerate(archives, start=1):
                ctx.check_cancel()
                ctx.update(percent=0, bytes_done=0, bytes_total=0,
                           detail=f"Extracting {arc.name} ({idx}/{len(archives)})…")
                ctx.log(f"Auto-extract {arc.name} ({mode})")
                out = await extract_archive(self.files, arc, arc.parent, mode, ctx)
                extracted.append(out)
                done.append(out.name if mode == "folder" else arc.name)
                if delete:
                    for vol in _archive_volumes(arc):
                        try:
                            vol.unlink()
                            ctx.log(f"Deleted {vol.name}")
                        except OSError as exc:
                            ctx.log(f"Could not delete {vol.name}: {exc}")
            if archives:
                detail = f"{detail} · extracted {len(archives)}"
                if len(placed) == 1 and placed[0].is_file():
                    target = self._rel(root_real, placed[0].parent)
            else:
                ctx.log("Auto-extract: no archive in this download")
        if meta.get("seeding"):
            detail = f"{detail} · seeding"
        # The one thing this download added (a game folder or file), for the
        # job card's "Add to Steam…"; none when it placed several.
        added, added_dir = "", False
        if len(placed) == 1 and not (mode == "here" and archives):
            item = extracted[0] if mode == "folder" and len(extracted) == 1 else placed[0]
            if item.exists():
                added, added_dir = self._rel(root_real, item), item.is_dir()
        return {"target": target, "detail": detail, "meta": {"added": added, "added_dir": added_dir}}

    # ----------------------------------------------------------------- HTTP

    async def start_url(
        self,
        root_id: str,
        rel_dir: str,
        url: str,
        filename: str = "",
        auto_extract: str = "",
        delete_archive: bool = False,
    ) -> dict[str, Any]:
        parsed = check_url(str(url), self.blocked)
        root_real, dest = self._dest_dir(root_id, rel_dir)
        name = safe_filename(filename) if str(filename or "").strip() else ""
        mode, delete = self._options(auto_extract, delete_archive)
        self.files.check_free_space(dest)
        display = name or safe_filename(unquote(parsed.path.rsplit("/", 1)[-1]), fallback=parsed.host or "download")
        job = self.jobs.create(
            "download",
            f"Download {display}",
            root=root_id,
            path=self._rel(root_real, dest),
            target=self._rel(root_real, dest),
            meta={"auto_extract": mode, "delete_archive": delete, "pausable": True, "resumable": False,
                  "host": parsed.host},
        )
        raw = self.jobs.raw(job["id"])
        assert raw is not None
        raw["_url"] = str(url).strip()
        raw["_name"] = name
        self.jobs.log(job["id"], f"GET {raw['_url']}")
        return self.jobs.run_job(job["id"], self._make_runner(job["id"]))

    def _session(self) -> aiohttp.ClientSession:
        connector = aiohttp.TCPConnector(
            resolver=GuardedResolver(self.blocked), limit=4, ttl_dns_cache=0, ssl=tls_context()
        )
        return aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=90),
            auto_decompress=False,
            trust_env=False,
            headers={"User-Agent": USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity"},
        )

    async def _open(self, session: aiohttp.ClientSession, url: URL, headers: dict[str, str]) -> aiohttp.ClientResponse:
        current = url
        for _hop in range(MAX_REDIRECTS + 1):
            resp = await session.get(current, headers=headers, allow_redirects=False)
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location", "")
                resp.release()
                if not loc:
                    raise FileError(502, f"HTTP {resp.status} without a Location header")
                current = check_url(current.join(URL(loc)), self.blocked)
                continue
            return resp
        raise FileError(502, f"Too many redirects (more than {MAX_REDIRECTS})")

    async def _http_body(self, ctx: JobContext, job: dict[str, Any]) -> list[Path]:
        job_id = job["id"]
        url = check_url(str(job.get("_url") or ""), self.blocked)
        _, dest = self._dest_dir(job["root"], job["target"])
        part = dest / f"{PART_PREFIX}{job_id}.part"
        job["_partial"] = [str(part)]
        ctx.update(meta={"resumable": True, "pausable": True})
        try:
            async with self._session() as session:
                for attempt in range(2):
                    have = part.stat().st_size if part.is_file() else 0
                    headers: dict[str, str] = {}
                    validator = job.get("_validator")
                    if have and validator:
                        headers["Range"] = f"bytes={have}-"
                        headers["If-Range"] = str(validator)
                    elif have:
                        have = 0
                    ctx.update(detail="Connecting…" if not have else "Resuming…")
                    resp = await self._open(session, url, headers)
                    async with resp:
                        if resp.status == 416 and have and attempt == 0:
                            ctx.log("Server refused the resume range; starting over")
                            part.unlink(missing_ok=True)
                            job.pop("_validator", None)
                            continue
                        if resp.status not in (200, 206):
                            raise FileError(502, f"HTTP {resp.status} {resp.reason or ''}".strip())
                        append = resp.status == 206 and have > 0
                        if append:
                            m = re.match(r"bytes (\d+)-", resp.headers.get("Content-Range", ""))
                            if not m or int(m.group(1)) != have:
                                raise FileError(502, "Server sent the wrong range; remove the job and retry")
                            ctx.log(f"Resuming at {have} bytes")
                        else:
                            have = 0
                        return [await self._stream(ctx, job, resp, dest, part, have, append)]
                raise FileError(502, "Download could not be resumed")
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if ctx.cancelled:
                raise JobCancelled() from exc
            msg = str(exc) or exc.__class__.__name__
            raise FileError(502, f"Download failed: {msg}") from exc

    async def _stream(
        self,
        ctx: JobContext,
        job: dict[str, Any],
        resp: aiohttp.ClientResponse,
        dest: Path,
        part: Path,
        have: int,
        append: bool,
    ) -> Path:
        if not job.get("_name"):
            cd_name = resp.content_disposition.filename if resp.content_disposition else None
            url_name = unquote(resp.url.path.rsplit("/", 1)[-1])
            job["_name"] = safe_filename(cd_name or url_name, fallback=resp.url.host or "download")
            ctx.update(title=f"Download {job['_name']}")
            ctx.log(f"Saving as {job['_name']}")
        etag = resp.headers.get("ETag", "")
        validator = etag if etag and not etag.startswith("W/") else resp.headers.get("Last-Modified", "")
        if validator:
            job["_validator"] = validator
        else:
            job.pop("_validator", None)
        length = resp.content_length
        total = have + length if length is not None else 0
        if length is not None:
            self.files.check_free_space(dest, length)
        flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
        fd = os.open(part, flags, 0o666)
        last = 0.0
        next_check = have + SPACE_CHECK_EVERY
        ctx.update(detail="Downloading", bytes_done=have, bytes_total=total,
                   percent=(have * 100 // total) if total else 0)
        with os.fdopen(fd, "ab" if append else "wb") as fh:
            async for chunk in resp.content.iter_chunked(CHUNK):
                ctx.check_cancel()
                await self.limiter.consume(len(chunk))
                fh.write(chunk)
                have += len(chunk)
                if have >= next_check:
                    self.files.check_free_space(dest)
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
            raise FileError(502, f"Connection closed early ({have} of {total} bytes); tap Resume")
        ctx.update(bytes_done=have, bytes_total=total or have, percent=100, detail="Finishing…")
        final = place_no_clobber(part, dest, str(job["_name"]))
        ctx.log(f"Saved {final.name} ({have} bytes)")
        return final

    # -------------------------------------------------------------- torrents

    async def read_console_torrent(self, root_id: str, rel_path: str) -> bytes:
        _, path = self.files.resolve_safe_path(root_id, rel_path)
        if not path.is_file():
            raise FileError(404, ".torrent file not found")
        if path.stat().st_size > MAX_TORRENT_BYTES:
            raise FileError(413, "Torrent file is too large")
        return await asyncio.to_thread(path.read_bytes)

    def inspect(self, data: bytes, root_id: str, rel_dir: str) -> dict[str, Any]:
        info = inspect_torrent(data)
        _, dest = self._dest_dir(root_id, rel_dir)
        usage = self.files.disk_usage(dest)
        info["free_bytes"] = usage["free_bytes"]
        info["headroom_bytes"] = self.files.min_free_bytes
        info["aria2c"] = bool(self.find_aria2c())
        return info

    async def start_torrent(
        self,
        root_id: str,
        rel_dir: str,
        *,
        torrent: bytes | None = None,
        magnet: str = "",
        select: Any = None,
        auto_extract: str = "",
        delete_archive: bool = False,
    ) -> dict[str, Any]:
        root_real, dest = self._dest_dir(root_id, rel_dir)
        mode, delete = self._options(auto_extract, delete_archive)
        if not self.find_aria2c():
            raise FileError(501, "aria2c is not installed: put a static aria2c in the plugin's bin/ folder "
                                 "or install the aria2 package")
        seeding = bool(self.settings.data.get("allow_seeding", False)) and not delete
        meta: dict[str, Any] = {"auto_extract": mode, "delete_archive": delete, "pausable": True,
                                "resumable": False, "seeding": False, "seed": seeding}
        if torrent is not None:
            info = inspect_torrent(torrent)
            chosen = parse_selection(select, info["files"])
            size = sum(f["size"] for f in info["files"] if not chosen or f["index"] in chosen)
            self.files.check_free_space(dest, size)
            title = f"Torrent {info['name']}"
            meta.update(files=len(chosen) or len(info["files"]), info_hash=info["info_hash"])
            bytes_total = size
        else:
            magnet = check_magnet(magnet)
            chosen = []
            self.files.check_free_space(dest)
            title = f"Magnet {magnet_name(magnet)}"
            bytes_total = 0
        job = self.jobs.create("torrent", title, root=root_id, path=self._rel(root_real, dest),
                               target=self._rel(root_real, dest), meta=meta)
        raw = self.jobs.raw(job["id"])
        assert raw is not None
        raw["bytes_total"] = bytes_total
        if torrent is not None:
            self.torrent_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            tfile = self.torrent_dir / f"{job['id']}.torrent"
            fd = os.open(tfile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(torrent)
            raw["_torrent_file"] = str(tfile)
        else:
            raw["_magnet"] = magnet
        raw["_select"] = ",".join(str(i) for i in chosen)
        raw["_gid"] = secrets.token_hex(8)
        files_note = f" (files {raw['_select']})" if chosen else ""
        self.jobs.log(job["id"], f"{title}{files_note} → {raw['target'] or '/'}")
        return self.jobs.run_job(job["id"], self._make_runner(job["id"]))

    async def _aria2_add(self, job: dict[str, Any], staging: Path) -> None:
        gid = str(job["_gid"])
        meta = job.get("meta") or {}
        opts: dict[str, str] = {"dir": str(staging), "gid": gid, "pause": "false"}
        if job.get("_select"):
            opts["select-file"] = str(job["_select"])
        if meta.get("seed"):
            opts["seed-ratio"] = "1.0"
            opts["seed-time"] = "120"  # minutes, whichever comes first
        else:
            opts["seed-time"] = "0"
        tfile = job.get("_torrent_file")
        if tfile:
            data = await asyncio.to_thread(Path(tfile).read_bytes)
            await self.aria2.call("aria2.addTorrent", base64.b64encode(data).decode("ascii"), [], opts)
        else:
            await self.aria2.call("aria2.addUri", [str(job["_magnet"])], opts)

    async def _torrent_body(self, ctx: JobContext, job: dict[str, Any]) -> list[Path]:
        job_id = job["id"]
        _, dest = self._dest_dir(job["root"], job["target"])
        staging = dest / f"{PART_PREFIX}{job_id}"
        staging.mkdir(mode=0o700, exist_ok=True)
        job["_partial"] = [str(staging)]
        ctx.update(detail="Starting aria2c…", meta={"resumable": True, "pausable": True})
        await self.aria2.ensure_running()
        gid = str(job["_gid"])
        try:
            st = await self.aria2.call("aria2.tellStatus", gid, ["status", "followedBy"])
        except Aria2Error:
            st = None
        follow = (st or {}).get("followedBy") or []
        if follow:
            # A magnet paused/stopped right after its metadata arrived: the
            # real download is the child gid.
            gid = str(follow[0])
            job["_gid"] = gid
            self.jobs.save_soon()
            try:
                st = await self.aria2.call("aria2.tellStatus", gid, ["status"])
            except Aria2Error:
                st = None
        if st is None:
            await self._aria2_add(job, staging)
        elif st.get("status") == "paused":
            await self.aria2.call("aria2.unpause", gid)
        elif st.get("status") in ("error", "removed", "complete"):
            await self._aria2_forget(gid)
            await self._aria2_add(job, staging)
        checked: set[str] = set()
        polls = 0
        try:
            while True:
                ctx.check_cancel()
                try:
                    st = await self.aria2.call(
                        "aria2.tellStatus", gid,
                        ["status", "totalLength", "completedLength", "downloadSpeed", "connections",
                         "numSeeders", "seeder", "errorMessage", "followedBy", "files", "bittorrent"],
                    )
                except Aria2Error as exc:
                    raise FileError(502, f"aria2c lost the torrent: {exc}") from exc
                follow = st.get("followedBy") or []
                if follow:
                    gid = str(follow[0])
                    job["_gid"] = gid
                    self.jobs.save_soon()
                    ctx.log("Metadata received")
                    continue
                status = st.get("status")
                total, done = selected_progress(st)
                metadata = not (st.get("bittorrent") or {}).get("info")
                if status == "error":
                    raise FileError(502, f"Torrent failed: {st.get('errorMessage') or 'aria2c error'}")
                if status == "removed":
                    raise FileError(502, "Torrent was removed from aria2c")
                if not metadata and gid not in checked and total:
                    checked.add(gid)
                    self._check_torrent_files(st, staging, dest, total - done, ctx)
                if metadata:
                    ctx.update(detail="Fetching metadata…", meta={"peers": int(st.get("connections") or 0)})
                else:
                    peers = int(st.get("connections") or 0)
                    seeds = int(st.get("numSeeders") or 0)
                    ctx.update(
                        bytes_done=done, bytes_total=total,
                        percent=(done * 100 // total) if total else 0,
                        detail=f"{seeds} seeds · {peers} peers",
                    )
                    if status == "complete" or (total and done >= total and st.get("seeder") == "true"):
                        return await self._torrent_finish(ctx, job, gid, st, staging, dest, status)
                polls += 1
                if polls % 10 == 0:
                    self.files.check_free_space(dest)
                await asyncio.sleep(ARIA2_POLL)
        except BaseException:
            if self.jobs.shutting_down:
                raise
            if ctx.pause_requested:
                try:
                    await self.aria2.call("aria2.forcePause", gid)
                except Exception:  # noqa: BLE001
                    pass
            else:
                # Cancelled or failed: stop transferring (a Resume re-adds it).
                await self._aria2_forget(gid)
            raise

    def _check_torrent_files(self, st: dict[str, Any], staging: Path, dest: Path, remaining: int,
                             ctx: JobContext) -> None:
        """Magnets: the real file list arrives with the metadata; check it
        like a .torrent (paths stay inside staging, enough free space)."""
        base = os.path.realpath(staging)
        for f in st.get("files") or []:
            path = str(f.get("path") or "")
            if not path or path.startswith("[METADATA]"):
                continue
            real = os.path.realpath(path)
            if os.path.commonpath([base, real]) != base:
                raise FileError(400, f"Torrent contains an unsafe path: {path}")
        self.files.check_free_space(dest, max(0, remaining))
        ctx.log(f"Torrent files checked: {len(st.get('files') or [])} entries, {remaining} bytes to fetch")

    async def _torrent_finish(self, ctx: JobContext, job: dict[str, Any], gid: str, st: dict[str, Any],
                              staging: Path, dest: Path, status: str) -> list[Path]:
        ctx.update(detail="Finishing…", percent=100)
        await asyncio.to_thread(verify_staging_tree, staging)
        # aria2's control files, and a copy of an uploaded .torrent named by its
        # info hash (only if rpc-save-upload-metadata were on), are not payload.
        children = [c for c in sorted(staging.iterdir())
                    if not c.name.endswith(".aria2") and not (c.is_file() and _HASH_TORRENT_RE.match(c.name))]
        if not children:
            raise FileError(500, "Torrent finished but no files were found")
        # aria2 reports "active + seeder" for a moment even with seed-time=0:
        # only the seeding setting (stored on the job at start) means seeding.
        seeding = bool((job.get("meta") or {}).get("seed")) and status != "complete" and st.get("seeder") == "true"
        placed: list[Path] = []
        if seeding:
            try:
                for child in children:
                    target = dest / unique_name(dest, child.name)
                    await asyncio.to_thread(_hardlink_tree, child, target)
                    placed.append(target)
            except OSError as exc:
                ctx.log(f"Cannot keep seeding here ({exc}); stopping the seed")
                for p in placed:
                    shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
                placed = []
                seeding = False
                await self._aria2_forget(gid)
        else:
            await self._aria2_forget(gid)
        if seeding:
            job["_seed_gid"] = gid
            job["_seed_dir"] = str(staging)
            job.pop("_gid", None)
            ctx.update(meta={"seeding": True})
            ctx.log("Download complete; seeding from a hidden copy (hard links, no extra space)")
            self._schedule_idle_check()
        else:
            for child in children:
                placed.append(await asyncio.to_thread(place_no_clobber, child, dest, child.name))
            await asyncio.to_thread(shutil.rmtree, staging, True)
            job.pop("_gid", None)
        tfile = job.pop("_torrent_file", None)
        if tfile:
            Path(tfile).unlink(missing_ok=True)
        job.pop("_magnet", None)
        ctx.log("Saved " + ", ".join(p.name for p in placed))
        return placed

    # --------------------------------------------------------- pause/resume

    def pause(self, job_id: str) -> dict[str, Any]:
        job = self.jobs.raw(job_id)
        if job is None:
            raise FileError(404, "Job not found")
        if job.get("kind") not in DOWNLOAD_KINDS:
            raise FileError(400, "Only downloads can be paused")
        if not self.jobs.pause(job_id):
            raise FileError(409, "Download is not running")
        return self.jobs.get(job_id) or {}

    def resume(self, job_id: str) -> dict[str, Any]:
        job = self.jobs.raw(job_id)
        if job is None:
            raise FileError(404, "Job not found")
        if job.get("kind") not in DOWNLOAD_KINDS:
            raise FileError(400, "Only downloads can be resumed")
        if job.get("status") not in RESUMABLE_STATUSES:
            raise FileError(409, "Download is not paused or stopped")
        if job.get("kind") == "download" and not job.get("_url"):
            raise FileError(409, "This download can't be resumed")
        if job.get("kind") == "torrent" and not (job.get("_torrent_file") or job.get("_magnet")):
            raise FileError(409, "This torrent can't be resumed")
        try:
            return self.jobs.resume(job_id, self._make_runner(job_id))
        except ValueError as exc:
            raise FileError(409, str(exc)) from exc

    # ------------------------------------------------------------- shutdown

    def shutdown_now(self) -> None:
        """Synchronous unload step, before ``jobs.shutdown_now()``: stop
        aria2c (bounded, ~2 s) so its session and control files are flushed."""
        if self._game_task is not None:
            self._game_task.cancel()
            self._game_task = None
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        self.aria2.shutdown_now(ARIA2_STOP_BUDGET)

    async def close(self) -> None:
        self.shutdown_now()
        await self.aria2.close_http()
