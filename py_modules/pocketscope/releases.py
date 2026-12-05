"""Release URL resolver: GitHub, GitLab and Forgejo/Gitea releases, or a
direct download URL, down to the Linux x86-64 files worth installing.

Strictly on demand (no background polling: GitHub allows 60 unauthenticated
API calls an hour), with a short in-memory cache so Resolve → Install does
not ask twice. Every request goes through the downloads' SSRF guard (no
loopback, checked on each redirect and at DNS time) and the explicit CA
bundle (Decky's frozen Python has no default CA path).

Asset names are filtered by whole words: ``win``/``mac``/``darwin``/``arm64``/
``aarch64``… builds are dropped, so ``Foo-1.0-Win64.zip`` never reaches the
installer while ``Darwinia-linux.tar.gz`` does (``darwinia`` is not
``darwin``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Callable
from urllib.parse import quote, unquote

import aiohttp
from yarl import URL

from . import __version__
from .downloads import GuardedResolver, blocked_address, check_url, tls_context
from .files import FileError

GITHUB_API = "https://api.github.com"
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_REDIRECTS = 5
CACHE_SECONDS = 120.0
GITLAB_RELEASES_PAGE = 20

SOURCE_TYPES = ("github", "gitlab", "forgejo", "direct")

_TAR_EXTS = (".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tbz2", ".tar.zst", ".tzst", ".tar")
# Whole-word tokens of builds for other systems or CPUs. ``x86_64`` is folded
# into one token first, so a bare ``x86`` means 32-bit.
_EXCLUDE_TOKENS = frozenset(
    {
        "win", "win32", "win64", "windows", "msvc", "mingw",
        "mac", "macos", "osx", "darwin", "apple",
        "arm", "arm32", "arm64", "aarch64", "armhf", "armel", "armv6", "armv7", "armv7l", "riscv64",
        "i386", "i686", "x86", "ia32",
        "android", "ios", "freebsd", "openbsd",
        "source", "src", "debug", "dbg", "symbols", "pdb",
    }
)
_X64_RE = re.compile(r"x86[_-]64", re.I)
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_GH_PATH_RE = re.compile(
    r"^/(?P<o>[A-Za-z0-9_.-]+)/(?P<r>[A-Za-z0-9_.-]+?)(?:\.git)?"
    r"(?:/releases(?:/(?:latest|tag/(?P<tag>[^/]+)|download/(?P<dtag>[^/]+)/(?P<asset>[^/]+)))?)?/?$"
)
_FJ_PATH_RE = re.compile(
    r"^/(?P<o>[A-Za-z0-9_.-]+)/(?P<r>[A-Za-z0-9_.-]+?)(?:\.git)?"
    r"/releases(?:/(?:latest|tag/(?P<tag>[^/]+)|download/(?P<dtag>[^/]+)/(?P<asset>[^/]+)))?/?$"
)
_GL_RELEASE_RE = re.compile(r"^releases(?:/(?:permalink/latest|(?P<tag>[^/]+)))?/?$")
_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def asset_kind(name: str) -> str | None:
    """``appimage`` / ``archive`` / ``flatpak`` from the file name, or None."""
    lower = name.lower()
    if lower.endswith(".appimage"):
        return "appimage"
    if lower.endswith(_TAR_EXTS) or lower.endswith(".zip"):
        return "archive"
    if lower.endswith((".flatpak", ".flatpakref")):
        return "flatpak"
    return None


def name_tokens(name: str) -> list[str]:
    return [t for t in _TOKEN_SPLIT_RE.split(_X64_RE.sub("x8664", name.lower())) if t]


def excluded_asset(name: str) -> bool:
    """True for builds for Windows, macOS, ARM, 32-bit… (whole words only)."""
    return any(t in _EXCLUDE_TOKENS for t in name_tokens(name))


def score_asset(name: str, kind: str) -> int:
    tokens = set(name_tokens(name))
    score = {"appimage": 30, "archive": 20, "flatpak": 5}.get(kind, 0)
    if name.lower().endswith(".zip"):
        score -= 8  # zips are as often Windows builds as Linux ones
    if kind == "appimage" or "linux" in tokens or "linux64" in tokens:  # an AppImage is Linux by definition
        score += 20
    if tokens & {"x8664", "amd64", "x64", "64bit"}:
        score += 10
    return score


def filter_assets(assets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Linux x86-64 candidates, best first, each with ``kind``, ``score`` and
    ``installable`` (Flatpak files are listed but go to the Flatpak manager)."""
    out = []
    for a in assets:
        name = str(a.get("name") or "")
        kind = asset_kind(name)
        if kind is None or excluded_asset(name):
            continue
        out.append({**a, "kind": kind, "score": score_asset(name, kind), "installable": kind != "flatpak"})
    out.sort(key=lambda a: (-a["score"], a["name"].lower()))
    return out


# A run of digits (``1.2.3``, ``2026-11-12``, ``86_64``) or a commit hash.
_VERSIONISH_RE = re.compile(
    r"(?P<hex>(?<![A-Za-z0-9])(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![A-Za-z0-9]))"
    r"|(?P<num>\d+(?:[._-]\d+)*)"
)


def asset_pattern(name: str) -> str:
    """A regex that matches the same file in a later release:
    ``Foo-1.2.3-x86_64.AppImage`` → ``Foo-<num>-x<num>.AppImage``."""
    out = ["(?i)"]
    pos = 0
    for m in _VERSIONISH_RE.finditer(name):
        out.append(re.escape(name[pos : m.start()]))
        out.append(r"[0-9a-f]{7,40}" if m.group("hex") else r"\d+(?:[._-]\d+)*")
        pos = m.end()
    out.append(re.escape(name[pos:]))
    return "".join(out)


def match_pattern(pattern: str, name: str) -> bool:
    if not pattern:
        return False
    try:
        return re.fullmatch(pattern, name) is not None
    except re.error:
        return False


# ---------------------------------------------------------------- URL parsing


def parse_source(raw: str, blocked: Callable[[str], bool] = blocked_address) -> dict[str, Any]:
    """What a pasted URL points at: ``{type, url, host, repo, tag, asset}``.

    ``github.com/<o>/<r>`` (and its ``/releases``, ``/releases/latest``,
    ``/releases/tag/<t>``, ``/releases/download/<t>/<file>`` pages);
    ``gitlab.com/<ns>/<project>`` or any ``…/-/releases`` URL; Codeberg or any
    other ``/<o>/<r>/releases…`` URL (Forgejo/Gitea); everything else is a
    direct download."""
    url = check_url(str(raw or ""), blocked)
    host = (url.host or "").lower().rstrip(".")
    path = url.path or "/"
    base = {"url": str(url), "host": host, "scheme": url.scheme, "port": url.explicit_port}
    if host in ("github.com", "www.github.com"):
        m = _GH_PATH_RE.match(path)
        if not m:
            raise FileError(400, "Paste the project's GitHub page or its Releases page")
        return {
            **base,
            "type": "github",
            "repo": f"{m.group('o')}/{m.group('r')}",
            "tag": unquote(m.group("tag") or m.group("dtag") or "") or None,
            "asset": unquote(m.group("asset") or "") or None,
        }
    if "/-/" in path or host == "gitlab.com":
        project, _, rest = path.strip("/").partition("/-/")
        gl = _GL_RELEASE_RE.match(rest) if rest else None
        # Other ``/-/`` links (raw files, package downloads) are direct downloads.
        if project.count("/") >= 1 and (gl or not rest):
            tag = unquote(gl.group("tag") or "") or None if gl else None
            return {**base, "type": "gitlab", "repo": project, "tag": tag, "asset": None}
        if not rest:
            raise FileError(400, "Paste the project's GitLab page or its Releases page")
    m = _FJ_PATH_RE.match(path)
    if m or (host == "codeberg.org" and _GH_PATH_RE.match(path)):
        m = m or _GH_PATH_RE.match(path)
        assert m is not None
        return {
            **base,
            "type": "forgejo",
            "repo": f"{m.group('o')}/{m.group('r')}",
            "tag": unquote(m.group("tag") or m.group("dtag") or "") or None,
            "asset": unquote(m.group("asset") or "") or None,
        }
    name = unquote(path.rstrip("/").rsplit("/", 1)[-1])
    return {**base, "type": "direct", "repo": "", "tag": None, "asset": name or None}


def _origin(src: dict[str, Any]) -> str:
    port = f":{src['port']}" if src.get("port") else ""
    return f"{src['scheme']}://{src['host']}{port}"


def _sha(digest: Any) -> str | None:
    """GitHub's ``digest`` (``sha256:<hex>``)."""
    if isinstance(digest, str) and digest.lower().startswith("sha256:"):
        hexpart = digest.split(":", 1)[1].strip().lower()
        if _HEX_RE.match(hexpart):
            return hexpart
    return None


def _release(tag: Any, name: Any, published: Any, page: Any, prerelease: Any, assets: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "tag": str(tag or ""),
        "name": str(name or tag or ""),
        "published_at": str(published or ""),
        "page": str(page or ""),
        "prerelease": bool(prerelease),
        "assets": assets,
    }


def _norm_github(rel: dict[str, Any]) -> dict[str, Any]:
    assets = []
    for a in rel.get("assets") or []:
        if isinstance(a, dict) and a.get("name") and a.get("browser_download_url"):
            assets.append(
                {
                    "name": str(a["name"]),
                    "url": str(a["browser_download_url"]),
                    "size": int(a.get("size") or 0),
                    "sha256": _sha(a.get("digest")),
                }
            )
    return _release(rel.get("tag_name"), rel.get("name"), rel.get("published_at"), rel.get("html_url"),
                    rel.get("prerelease"), assets)


def _norm_forgejo(rel: dict[str, Any]) -> dict[str, Any]:
    assets = []
    for a in rel.get("assets") or []:
        if isinstance(a, dict) and a.get("name") and a.get("browser_download_url"):
            assets.append({"name": str(a["name"]), "url": str(a["browser_download_url"]),
                           "size": int(a.get("size") or 0), "sha256": None})
    return _release(rel.get("tag_name"), rel.get("name"), rel.get("published_at"), rel.get("html_url"),
                    rel.get("prerelease"), assets)


def _norm_gitlab(rel: dict[str, Any]) -> dict[str, Any]:
    assets = []
    links = ((rel.get("assets") or {}).get("links") or []) if isinstance(rel.get("assets"), dict) else []
    for a in links:
        if not isinstance(a, dict) or not a.get("name"):
            continue
        url = a.get("direct_asset_url") or a.get("url")
        if url:
            assets.append({"name": str(a["name"]), "url": str(url), "size": 0, "sha256": None})
    page = ((rel.get("_links") or {}).get("self")) if isinstance(rel.get("_links"), dict) else ""
    return _release(rel.get("tag_name"), rel.get("name"), rel.get("released_at") or rel.get("created_at"), page,
                    rel.get("upcoming_release"), assets)


class ReleaseResolver:
    """Fetches release metadata on demand (see the module docstring)."""

    def __init__(
        self,
        blocked: Callable[[str], bool] = blocked_address,
        *,
        github_api: str = GITHUB_API,
        logger: logging.Logger | None = None,
        ssl: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.blocked = blocked
        self.github_api = github_api.rstrip("/")
        self.logger = logger or logging.getLogger("pocketscope.releases")
        self._ssl = ssl
        self._clock = clock
        self._cache: dict[str, tuple[float, Any]] = {}
        self.calls = 0  # API requests made (tests check the cache)

    def _ssl_ctx(self) -> Any:
        if self._ssl is None:
            self._ssl = tls_context()
        return self._ssl

    def _session(self) -> aiohttp.ClientSession:
        connector = aiohttp.TCPConnector(resolver=GuardedResolver(self.blocked), ttl_dns_cache=0, ssl=self._ssl_ctx())
        return aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=20),
            trust_env=False,
            headers={"User-Agent": f"PocketScope/{__version__}", "Accept": "application/json"},
        )

    async def fetch_json(
        self, url: str, headers: dict[str, str] | None = None, *, label: str = "", fresh: bool = False
    ) -> Any:
        """GET JSON with the SSRF guard on every hop; cached for a short while
        (``fresh`` skips the cache, e.g. for an explicit Check updates)."""
        now = self._clock()
        hit = None if fresh else self._cache.get(url)
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
        label = label or (URL(url).host or "the server")
        current = check_url(url, self.blocked)
        try:
            async with self._session() as session:
                for _hop in range(MAX_REDIRECTS + 1):
                    self.calls += 1
                    async with session.get(current, headers=headers or {}, allow_redirects=False) as resp:
                        if resp.status in (301, 302, 303, 307, 308):
                            loc = resp.headers.get("Location", "")
                            if not loc:
                                raise FileError(502, f"{label} answered {resp.status} without a Location")
                            current = check_url(current.join(URL(loc)), self.blocked)
                            continue
                        self._check_status(resp, label)
                        buf = bytearray()
                        async for chunk in resp.content.iter_chunked(65536):
                            buf += chunk
                            if len(buf) > MAX_JSON_BYTES:
                                raise FileError(502, f"{label} sent too much data")
                        try:
                            data = json.loads(bytes(buf).decode("utf-8"))
                        except ValueError as exc:
                            raise FileError(502, f"{label} sent an unexpected answer") from exc
                        self._cache[url] = (now, data)
                        if len(self._cache) > 64:
                            self._cache.pop(next(iter(self._cache)))
                        return data
                raise FileError(502, f"{label}: too many redirects")
        except FileError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise FileError(502, f"{label} unreachable ({type(exc).__name__})") from exc

    @staticmethod
    def _check_status(resp: aiohttp.ClientResponse, label: str) -> None:
        if resp.status == 200:
            return
        if resp.status in (403, 429) and resp.headers.get("X-RateLimit-Remaining") == "0":
            reset = resp.headers.get("X-RateLimit-Reset", "")
            when = ""
            if reset.isdigit():
                when = " after " + time.strftime("%H:%M", time.localtime(int(reset)))
            raise FileError(429, f"{label} allows 60 checks an hour and they are used up; try again{when}")
        if resp.status == 404:
            raise FileError(404, "No release found: the project has no published release, or the link is wrong")
        raise FileError(502, f"{label} answered {resp.status}")

    # ----------------------------------------------------------------- API

    async def release(self, src: dict[str, Any], tag: str | None = None, *, fresh: bool = False) -> dict[str, Any]:
        """The release ``tag`` (default: the source's own tag, else the latest)."""
        kind = src["type"]
        tag = tag if tag is not None else src.get("tag")
        if kind == "github":
            gh = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
            path = f"/releases/tags/{quote(tag, safe='')}" if tag else "/releases/latest"
            data = await self.fetch_json(f"{self.github_api}/repos/{src['repo']}{path}", gh, label="GitHub", fresh=fresh)
            if not isinstance(data, dict):
                raise FileError(502, "GitHub sent an unexpected answer")
            return _norm_github(data)
        if kind == "forgejo":
            path = f"/releases/tags/{quote(tag, safe='')}" if tag else "/releases/latest"
            data = await self.fetch_json(f"{_origin(src)}/api/v1/repos/{src['repo']}{path}", label=src["host"], fresh=fresh)
            if not isinstance(data, dict):
                raise FileError(502, f"{src['host']} sent an unexpected answer")
            return _norm_forgejo(data)
        if kind == "gitlab":
            project = quote(src["repo"], safe="")
            api = f"{_origin(src)}/api/v4/projects/{project}/releases"
            if tag:
                data = await self.fetch_json(f"{api}/{quote(tag, safe='')}", label=src["host"], fresh=fresh)
                if not isinstance(data, dict):
                    raise FileError(502, f"{src['host']} sent an unexpected answer")
                return _norm_gitlab(data)
            data = await self.fetch_json(f"{api}?per_page={GITLAB_RELEASES_PAGE}", label=src["host"], fresh=fresh)
            rels = [r for r in data if isinstance(r, dict) and not r.get("upcoming_release")] if isinstance(data, list) else []
            if not rels:
                raise FileError(404, "No release found: the project has no published release, or the link is wrong")
            return _norm_gitlab(rels[0])
        raise FileError(400, "A direct download link has no releases")

    async def resolve(self, raw_url: str) -> dict[str, Any]:
        """``{source, release, assets, recommended}`` for the phone: ``assets``
        are the Linux x86-64 candidates, best first."""
        src = parse_source(raw_url, self.blocked)
        if src["type"] == "direct":
            name = src.get("asset") or src["host"]
            kind = asset_kind(name)
            if kind == "flatpak":
                assets = [{"name": name, "url": src["url"], "size": 0, "sha256": None, "kind": kind,
                           "score": 0, "installable": False}]
            else:
                # No extension (a ``?id=`` link): the bytes decide after the download.
                assets = [{"name": name, "url": src["url"], "size": 0, "sha256": None, "kind": kind or "unknown",
                           "score": 0, "installable": True}]
            return {"source": _public_source(src), "release": None, "assets": assets,
                    "recommended": name, "skipped": 0}
        rel = await self.release(src)
        assets = filter_assets(rel["assets"])
        if src.get("asset"):
            # A link to one file of a release: that file first, if it qualifies.
            assets.sort(key=lambda a: a["name"] != src["asset"])
        recommended = next((a["name"] for a in assets if a["installable"]), None)
        return {
            "source": _public_source(src),
            "release": {k: v for k, v in rel.items() if k != "assets"},
            "assets": assets,
            "recommended": recommended,
            "skipped": len(rel["assets"]) - len(assets),
        }


def _public_source(src: dict[str, Any]) -> dict[str, Any]:
    return {k: src.get(k) for k in ("type", "url", "host", "repo", "tag", "asset")}
