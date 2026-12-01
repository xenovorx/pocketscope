"""Set the console clipboard from the phone.

Layered strategy (Phase 0 findings on a Gamescope session):

1. **Steam CEF** (``127.0.0.1:8080``, the remote-debugging port Decky Loader
   itself relies on): run ``document.execCommand('copy')`` inside the
   ``Steam Big Picture Mode`` tab, which owns X11 ``:0``'s ``CLIPBOARD``.
   ``SharedJSContext`` is unfocused/offscreen and does *not* work.
2. **CLI fallbacks** when present: ``wl-copy`` (Gamescope Wayland socket),
   ``xclip`` / ``xsel`` (X11 ``:0``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any

import aiohttp

DEFAULT_CEF_URL = "http://127.0.0.1:8080"
STEAM_TAB_TITLES = ("Steam Big Picture Mode",)
MAX_CLIPBOARD = 64 * 1024

_COPY_JS = """(() => {
  const text = %s;
  const prev = document.activeElement;
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.setAttribute('readonly', '');
  ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0;pointer-events:none';
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
  ta.remove();
  try { if (prev && prev.focus) prev.focus({ preventScroll: true }); } catch (e) {}
  return ok;
})()"""


class ClipboardError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def read_session_env(uid: int | None = None, env_file: Path | None = None) -> dict[str, str]:
    """Display variables of the Gamescope session (the plugin's own env lacks them)."""
    uid = os.getuid() if uid is None else uid
    runtime = f"/run/user/{uid}"
    env = {"XDG_RUNTIME_DIR": runtime, "DISPLAY": ":0"}
    path = env_file or Path(runtime) / "gamescope-environment"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return env
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if key in ("DISPLAY", "XDG_RUNTIME_DIR", "XAUTHORITY"):
            env[key] = value
        elif key == "GAMESCOPE_WAYLAND_DISPLAY":
            env["WAYLAND_DISPLAY"] = value
    return env


class ClipboardBridge:
    def __init__(
        self,
        cef_url: str = DEFAULT_CEF_URL,
        tab_titles: tuple[str, ...] = STEAM_TAB_TITLES,
        search_path: str | None = None,
        env_file: Path | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.cef_url = cef_url.rstrip("/")
        self.tab_titles = tab_titles
        self.search_path = search_path
        self.env_file = env_file
        self.logger = logger or logging.getLogger("pocketscope.clipboard")

    def cli_tools(self) -> list[str]:
        return [t for t in ("wl-copy", "xclip", "xsel") if shutil.which(t, path=self.search_path)]

    async def set_text(self, text: str) -> dict[str, Any]:
        if not isinstance(text, str) or text == "":
            raise ClipboardError(400, "Text required")
        if len(text.encode("utf-8")) > MAX_CLIPBOARD:
            raise ClipboardError(413, f"Clipboard text too long (max {MAX_CLIPBOARD // 1024} KiB)")
        errors: list[str] = []
        try:
            if await self._set_via_cef(text):
                return {"ok": True, "method": "steam-cef"}
            errors.append("Steam: copy returned false")
        except ClipboardError as exc:
            errors.append(f"Steam: {exc.message}")
        for tool in self.cli_tools():
            try:
                await self._set_via_cli(tool, text)
                return {"ok": True, "method": tool}
            except ClipboardError as exc:
                errors.append(f"{tool}: {exc.message}")
        self.logger.warning("Clipboard set failed: %s", "; ".join(errors))
        raise ClipboardError(503, "Could not set the console clipboard (" + "; ".join(errors) + ")")

    async def _set_via_cef(self, text: str) -> bool:
        timeout = aiohttp.ClientTimeout(total=4.0)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(f"{self.cef_url}/json") as resp:
                    tabs = await resp.json(content_type=None)
                tab = next(
                    (
                        t
                        for title in self.tab_titles
                        for t in tabs
                        if isinstance(t, dict) and t.get("title") == title and t.get("webSocketDebuggerUrl")
                    ),
                    None,
                )
                if tab is None:
                    raise ClipboardError(503, "Big Picture tab not found (is Steam in Game Mode?)")
                async with session.ws_connect(tab["webSocketDebuggerUrl"], max_msg_size=0) as ws:
                    await ws.send_json(
                        {
                            "id": 1,
                            "method": "Runtime.evaluate",
                            "params": {
                                "expression": _COPY_JS % json.dumps(text),
                                "returnByValue": True,
                                "userGesture": True,
                            },
                        }
                    )
                    while True:
                        msg = await ws.receive_json(timeout=3.0)
                        if msg.get("id") == 1:
                            break
        except ClipboardError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, KeyError, TypeError) as exc:
            raise ClipboardError(503, f"Steam CEF unreachable ({type(exc).__name__})") from exc
        if "error" in msg:
            raise ClipboardError(503, str(msg["error"].get("message", "CDP error")))
        result = msg.get("result", {})
        if "exceptionDetails" in result:
            raise ClipboardError(503, "copy script threw")
        return bool(result.get("result", {}).get("value"))

    async def _set_via_cli(self, tool: str, text: str) -> None:
        binary = shutil.which(tool, path=self.search_path)
        if not binary:
            raise ClipboardError(503, "not installed")
        args = {
            "wl-copy": [binary],
            "xclip": [binary, "-selection", "clipboard", "-in"],
            "xsel": [binary, "--clipboard", "--input"],
        }[tool]
        env = dict(os.environ)
        env.update(read_session_env(env_file=self.env_file))
        try:
            # xclip/xsel/wl-copy fork a child that keeps serving the selection and
            # inherits any pipes, so only stdin is a pipe and we wait for the parent.
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
            assert proc.stdin is not None
            proc.stdin.write(text.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except asyncio.TimeoutError as exc:
            raise ClipboardError(503, "timed out") from exc
        except (OSError, BrokenPipeError) as exc:
            raise ClipboardError(503, str(exc)) from exc
        if proc.returncode != 0:
            raise ClipboardError(503, f"exit {proc.returncode}")
