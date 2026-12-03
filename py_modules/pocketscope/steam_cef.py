"""Talk to the Steam client's own UI through its CEF remote-debugging port.

Steam (and Decky Loader, which relies on the same port) exposes Chrome
DevTools on ``127.0.0.1:8080``. ``SteamCef.evaluate`` runs one JavaScript
expression in a named tab and returns its JSON value:

* ``SharedJSContext``: the library UI; it holds ``SteamClient``, ``appStore``
  and the webpack modules, so all shortcut / compat-tool work happens there.
* ``Steam Big Picture Mode``: the focused Game Mode window; only it can write
  the X11 clipboard (``clipboard.py``).

The port only listens on loopback. Nothing here edits ``shortcuts.vdf``: Steam
keeps its own state and writes the file itself.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from typing import Any, Iterable

import aiohttp

DEFAULT_CEF_URL = "http://127.0.0.1:8080"
SHARED_CONTEXT = ("SharedJSContext",)
BIG_PICTURE = ("Steam Big Picture Mode",)


class SteamError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class SteamCef:
    def __init__(self, cef_url: str = DEFAULT_CEF_URL, logger: logging.Logger | None = None) -> None:
        self.cef_url = cef_url.rstrip("/")
        self.logger = logger or logging.getLogger("pocketscope.steam")
        self._ids = itertools.count(1)

    async def tabs(self, timeout: float = 3.0) -> list[dict[str, Any]]:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                async with session.get(f"{self.cef_url}/json") as resp:
                    data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
            raise SteamError(503, f"Steam CEF unreachable ({type(exc).__name__})") from exc
        return [t for t in data if isinstance(t, dict)] if isinstance(data, list) else []

    async def evaluate(
        self,
        expression: str,
        *,
        tabs: Iterable[str] = SHARED_CONTEXT,
        timeout: float = 8.0,
        await_promise: bool = True,
        user_gesture: bool = False,
        missing_message: str = "Steam's UI was not found (is Steam running?)",
    ) -> Any:
        """Evaluate ``expression`` in the first tab whose title matches and
        return its JSON value. Raises ``SteamError`` on any failure."""
        titles = tuple(tabs)
        msg_id = next(self._ids)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout + 2.0)) as session:
                async with session.get(f"{self.cef_url}/json") as resp:
                    listing = await resp.json(content_type=None)
                tab = next(
                    (
                        t
                        for title in titles
                        for t in (listing if isinstance(listing, list) else [])
                        if isinstance(t, dict) and t.get("title") == title and t.get("webSocketDebuggerUrl")
                    ),
                    None,
                )
                if tab is None:
                    raise SteamError(503, missing_message)
                async with session.ws_connect(tab["webSocketDebuggerUrl"], max_msg_size=0) as ws:
                    await ws.send_json(
                        {
                            "id": msg_id,
                            "method": "Runtime.evaluate",
                            "params": {
                                "expression": expression,
                                "returnByValue": True,
                                "awaitPromise": await_promise,
                                "userGesture": user_gesture,
                            },
                        }
                    )
                    while True:
                        msg = await ws.receive_json(timeout=timeout)
                        if isinstance(msg, dict) and msg.get("id") == msg_id:
                            break
        except SteamError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, KeyError, TypeError) as exc:
            raise SteamError(503, f"Steam CEF unreachable ({type(exc).__name__})") from exc
        if "error" in msg:
            err = msg["error"]
            raise SteamError(503, str(err.get("message", "CDP error")) if isinstance(err, dict) else "CDP error")
        result = msg.get("result", {})
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            text = ""
            if isinstance(details, dict):
                exc_obj = details.get("exception") or {}
                text = str(exc_obj.get("description") or details.get("text") or "")
            first = text.splitlines()[0] if text else "script error"
            self.logger.warning("Steam script error: %s", first)
            raise SteamError(502, f"Steam: {first[:300]}")
        return result.get("result", {}).get("value")
