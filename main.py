"""Decky Loader entrypoint for PocketScope."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import decky

_PLUGIN_DIR = Path(getattr(decky, "DECKY_PLUGIN_DIR", Path(__file__).resolve().parent))
_PY_MODULES = _PLUGIN_DIR / "py_modules"
if str(_PY_MODULES) not in sys.path:
    sys.path.insert(0, str(_PY_MODULES))

from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402


def _pwa_dir() -> Path:
    """Installed zips have ``pwa/`` at the plugin root (the Decky CLI copies
    ``defaults/*`` there); a git checkout keeps it under ``defaults/pwa``."""
    installed = _PLUGIN_DIR / "pwa"
    return installed if installed.is_dir() else _PLUGIN_DIR / "defaults" / "pwa"


class Plugin:
    """Decky v2 async plugin lifecycle and QAM RPC surface."""

    server: PocketScopeServer | None = None
    settings: SettingsStore | None = None

    async def _main(self) -> None:
        settings_dir = getattr(
            decky,
            "DECKY_PLUGIN_SETTINGS_DIR",
            os.path.join(os.path.expanduser("~"), ".config", "pocketscope"),
        )
        self.settings = SettingsStore(settings_dir)
        self.server = PocketScopeServer(
            settings=self.settings,
            pwa_dir=_pwa_dir(),
            logger=decky.logger,
            plugin_dir=_PLUGIN_DIR,
        )
        # Tell the QAM frontend (listening in definePlugin, so the panel needn't be open).
        self.server.updater.on_update = lambda status: decky.emit("pocketscope_update", status)
        await self.server.start()

    async def _unload(self) -> None:
        if self.server is None:
            return
        decky.logger.info("Unloading PocketScope")
        # Synchronous first: Decky 3.3.1 may never resume this coroutine after
        # its first real await (its plugin socket loop spins once the loader
        # closes it). So aria2c gets a bounded (~2 s) SIGTERM/save-session
        # stop, then the idle lock, extractor processes and jobs.json are
        # dealt with, all before awaiting anything.
        self.server.shutdown_now()
        try:
            # Decky SIGKILLs a plugin still alive 5 s after the stop request.
            await asyncio.wait_for(self.server.stop(), timeout=4.0)
            decky.logger.info("PocketScope unloaded")
        except asyncio.TimeoutError:
            decky.logger.warning("PocketScope unload timed out after 4 s")

    async def get_state(self) -> dict:
        if self.server is None:
            return {"running": False, "error": "Server not initialized", "interfaces": [], "clients": 0}
        return self.server.get_state()

    async def set_selected_ip(self, ip: str) -> dict:
        if self.settings is None or self.server is None:
            return {"ok": False, "error": "Not initialized"}
        self.settings.set_selected_ip(ip)
        return {"ok": True, "state": self.server.get_state()}

    async def set_port(self, port: int) -> dict:
        if self.server is None:
            return {"ok": False, "error": "Not initialized"}
        try:
            await self.server.restart(int(port))
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "state": self.server.get_state()}
        state = self.server.get_state()
        return {"ok": state["running"], "error": state["error"], "state": state}

    async def set_pin(self, enabled: bool, pin: str = "") -> dict:
        if self.settings is None or self.server is None:
            return {"ok": False, "error": "Not initialized"}
        try:
            self.settings.set_pin(bool(enabled), pin if pin else None)
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "state": self.server.get_state()}
        return {"ok": True, "state": self.server.get_state()}

    async def rotate_token(self) -> dict:
        if self.server is None:
            return {"ok": False, "error": "Not initialized"}
        await self.server.rotate_token()
        return {"ok": True, "state": self.server.get_state()}

    async def get_update_status(self) -> dict:
        if self.server is None:
            return {"has_update": False, "checked_ok": False, "error": "Not initialized"}
        return self.server.updater.cached_status()

    async def check_update(self, force: bool = False) -> dict:
        if self.server is None:
            return {"has_update": False, "checked_ok": False, "error": "Not initialized"}
        return await self.server.updater.check(force=bool(force))

    async def prepare_update(self) -> dict:
        """Download + verify the latest release zip; the QAM then hands Decky a file:// path."""
        if self.server is None:
            return {"ok": False, "error": "Not initialized"}
        return await self.server.prepare_update()
