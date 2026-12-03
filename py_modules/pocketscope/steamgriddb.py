"""Optional SteamGridDB artwork for non-Steam shortcuts.

Only used when the user saves their own SteamGridDB API key in Settings
(``steamgriddb_api_key`` in the ``0600`` settings file; ``GET /api/settings``
only says whether one is set). The key goes to ``www.steamgriddb.com`` and is
never logged. Images are fetched by the console from SteamGridDB's own hosts
only (``*.steamgriddb.com`` over HTTPS), capped in size, and must be PNG or
JPEG (what Steam's ``SetCustomArtworkForApp`` takes).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from urllib.parse import quote, urlsplit

import aiohttp

from . import __version__
from .downloads import tls_context
from .files import FileError

API_BASE = "https://www.steamgriddb.com/api/v2"
MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_RESULTS = 24
IMAGE_HOST_SUFFIX = ".steamgriddb.com"

_STATIC = {"types": "static", "nsfw": "false", "humor": "false"}
KINDS: dict[str, tuple[str, dict[str, str]]] = {
    "capsule": ("grids", {"dimensions": "600x900,342x482,660x930", "mimes": "image/png,image/jpeg", **_STATIC}),
    "wide": ("grids", {"dimensions": "920x430,460x215", "mimes": "image/png,image/jpeg", **_STATIC}),
    "hero": ("heroes", {"mimes": "image/png,image/jpeg", **_STATIC}),
    "logo": ("logos", {"mimes": "image/png", **_STATIC}),
    "icon": ("icons", {"mimes": "image/png", **_STATIC}),
}


def image_ext(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    return None


def allowed_image_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (
        parts.scheme == "https"
        and parts.port in (None, 443)
        and not parts.username
        and (host == "steamgriddb.com" or host.endswith(IMAGE_HOST_SUFFIX))
    )


class SteamGridDB:
    def __init__(
        self,
        api_key: Any,
        logger: logging.Logger | None = None,
        api_base: str = API_BASE,
        image_check: Any = allowed_image_url,
        ssl: Any = None,
    ) -> None:
        # ``api_key`` is a callable so a key saved in Settings applies at once.
        self._api_key = api_key
        self.logger = logger or logging.getLogger("pocketscope.steamgriddb")
        self.api_base = api_base.rstrip("/")
        self.image_check = image_check
        self._ssl = ssl

    def _ssl_ctx(self) -> Any:
        if self._ssl is None:
            self._ssl = tls_context()
        return self._ssl

    @property
    def enabled(self) -> bool:
        return bool(self._api_key())

    def _session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20),
            headers={"User-Agent": f"PocketScope/{__version__}"},
        )

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        key = self._api_key()
        if not key:
            raise FileError(400, "Add a SteamGridDB API key in Settings first")
        try:
            async with self._session() as session:
                async with session.get(
                    f"{self.api_base}{path}",
                    params=params,
                    headers={"Authorization": f"Bearer {key}"},
                    ssl=self._ssl_ctx(),
                ) as resp:
                    if resp.status == 401:
                        raise FileError(400, "SteamGridDB rejected the API key")
                    if resp.status == 404:
                        return []
                    if resp.status >= 400:
                        raise FileError(502, f"SteamGridDB answered {resp.status}")
                    body = await resp.json(content_type=None)
        except FileError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
            raise FileError(502, f"SteamGridDB unreachable ({type(exc).__name__})") from exc
        if not isinstance(body, dict) or not body.get("success", False):
            raise FileError(502, "Unexpected SteamGridDB answer")
        return body.get("data") or []

    async def search(self, query: str) -> list[dict[str, Any]]:
        query = str(query or "").strip()[:100]
        if not query:
            raise FileError(400, "Type a game name")
        data = await self._get(f"/search/autocomplete/{quote(query, safe='')}")
        out = []
        for g in data[:MAX_RESULTS] if isinstance(data, list) else []:
            if isinstance(g, dict) and isinstance(g.get("id"), int):
                out.append(
                    {
                        "id": g["id"],
                        "name": str(g.get("name") or ""),
                        "year": _year(g.get("release_date")),
                        "verified": bool(g.get("verified")),
                    }
                )
        return out

    async def assets(self, game_id: Any, kind: str) -> list[dict[str, Any]]:
        if kind not in KINDS:
            raise FileError(400, "Unknown artwork kind")
        try:
            gid = int(game_id)
        except (TypeError, ValueError) as exc:
            raise FileError(400, "Invalid SteamGridDB game id") from exc
        endpoint, params = KINDS[kind]
        data = await self._get(f"/{endpoint}/game/{gid}", params)
        out = []
        for a in data if isinstance(data, list) else []:
            if not isinstance(a, dict):
                continue
            url = str(a.get("url") or "")
            if not self.image_check(url):
                continue
            thumb = str(a.get("thumb") or url)
            out.append(
                {
                    "id": a.get("id"),
                    "url": url,
                    "thumb": thumb if self.image_check(thumb) else url,
                    "width": a.get("width"),
                    "height": a.get("height"),
                }
            )
            if len(out) >= MAX_RESULTS:
                break
        return out

    async def fetch_image(self, url: str) -> tuple[bytes, str]:
        if not self.image_check(url):
            raise FileError(400, "Only SteamGridDB images can be used")
        try:
            async with self._session() as session:
                async with session.get(url, ssl=self._ssl_ctx(), allow_redirects=False) as resp:
                    if resp.status != 200:
                        raise FileError(502, f"Image download failed ({resp.status})")
                    length = resp.content_length or 0
                    if length > MAX_IMAGE_BYTES:
                        raise FileError(413, "Image is too large")
                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        buf += chunk
                        if len(buf) > MAX_IMAGE_BYTES:
                            raise FileError(413, "Image is too large")
        except FileError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise FileError(502, f"Image download failed ({type(exc).__name__})") from exc
        data = bytes(buf)
        ext = image_ext(data)
        if ext is None:
            raise FileError(415, "Not a PNG or JPEG image")
        return data, ext


def _year(ts: Any) -> int | None:
    try:
        return time.gmtime(int(ts)).tm_year if ts else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None
