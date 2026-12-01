#!/usr/bin/env python3
"""Render README screenshots of the PWA from demo data (no real files or sensors).

Starts the real PocketScope server on 127.0.0.1 with a demo file root, the
Deck-like sensor fixture from the tests (values animated) and a fake input
device, then drives headless Chromium over the DevTools protocol at phone size.

Usage: ``.venv/bin/python scripts/screenshots.py`` (needs ``chromium`` on PATH).
Writes ``assets/screenshots/{status,files,monitor,input}.png``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))
sys.path.insert(0, str(ROOT / "tests"))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.files import FileManager, FileRoot  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402
from pocketscope.telemetry import TelemetryCollector, TelemetryHub  # noqa: E402
from test_input import FakeUInput, fast_input  # noqa: E402
from test_telemetry import _w, build_amd_handheld  # noqa: E402

PORT = 18797
CDP_PORT = 9335
OUT = ROOT / "assets" / "screenshots"


def demo_files(base: Path) -> Path:
    home = base / "home"
    for d in ("Emulation/roms/psx", "Emulation/bios", "Downloads", "Games/ports"):
        (home / d).mkdir(parents=True, exist_ok=True)
    (home / "Downloads" / "texture-pack-v2.7z").write_bytes(b"\0" * 180_000)
    (home / "Downloads" / "save-backup.zip").write_bytes(b"\0" * 42_000)
    (home / "Downloads" / "mod-loader.tar.gz").write_bytes(b"\0" * 2_400_000)
    (home / "Downloads" / "README.txt").write_text("demo\n", encoding="utf-8")
    return home


async def animate(proc: Path, sysr: Path, stop: asyncio.Event) -> None:
    """Advance the fixture's /proc/stat and GPU load so sparklines move."""
    user = idle = 0
    t = 0
    gpu_dev = sysr / "devices" / "pci" / "0000:04:00.0"
    while not stop.is_set():
        t += 1
        busy = 35 + 25 * math.sin(t / 3)
        user += int(busy)
        idle += int(100 - busy)
        cores = "\n".join(f"cpu{i} {user // 4 + i * 3} 0 0 {idle // 4} 0 0 0 0 0 0" for i in range(8))
        _w(proc / "stat", f"cpu  {user} 0 0 {idle} 0 0 0 0 0 0\n{cores}")
        _w(gpu_dev / "gpu_busy_percent", str(int(55 + 30 * math.sin(t / 2.5))))
        await asyncio.sleep(0.25)


async def main() -> int:
    if not shutil.which("chromium"):
        print("chromium not found", file=sys.stderr)
        return 1
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="pocketscope-shots-"))
    socket.gethostname = lambda: "steamdeck"  # type: ignore[assignment]
    proc, sysr = build_amd_handheld(tmp / "sensors")
    bat = sysr / "class" / "power_supply" / "BAT1"
    _w(bat / "capacity", "76")
    _w(bat / "status", "Discharging")
    _w(sysr / "class" / "hwmon" / "hwmon0" / "temp1_input", "68000")
    home = demo_files(tmp)
    settings = SettingsStore(tmp / "settings")
    fm = FileManager(settings=settings, roots=[FileRoot(id="home", label="Home", path=home)])
    hub = TelemetryHub(
        TelemetryCollector(
            proc_root=proc,
            sys_root=sysr,
            detect_nvidia=False,
            storage_paths=lambda: [("Home", home)],
        ),
        interval=0.25,
    )
    srv = PocketScopeServer(settings, ROOT / "defaults" / "pwa", file_manager=fm, telemetry=hub,
                            virtual_input=fast_input(FakeUInput()))
    runner = web.AppRunner(srv.build_app())
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", PORT).start()
    stop = asyncio.Event()
    anim = asyncio.create_task(animate(proc, sysr, stop))
    chrome = subprocess.Popen(
        ["chromium", "--headless=new", "--disable-gpu", "--no-first-run", "--hide-scrollbars",
         f"--user-data-dir={tmp / 'chrome'}", f"--remote-debugging-port={CDP_PORT}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(50):
                try:
                    tabs = await (await s.get(f"http://127.0.0.1:{CDP_PORT}/json")).json()
                    break
                except Exception:
                    await asyncio.sleep(0.2)
            page = next(t for t in tabs if t["type"] == "page")
            ws = await s.ws_connect(page["webSocketDebuggerUrl"], max_msg_size=0)
            seq = 0

            async def cmd(method: str, **params):
                nonlocal seq
                seq += 1
                my = seq
                await ws.send_json({"id": my, "method": method, "params": params})
                while True:
                    m = await ws.receive_json()
                    if m.get("method") == "Runtime.exceptionThrown":
                        raise RuntimeError(json.dumps(m["params"]["exceptionDetails"])[:500])
                    if m.get("id") == my:
                        return m.get("result", {})

            async def shot(name: str) -> None:
                res = await cmd("Page.captureScreenshot", format="png")
                (OUT / f"{name}.png").write_bytes(base64.b64decode(res["data"]))
                print(f"wrote assets/screenshots/{name}.png")

            async def tab(name: str, wait: float) -> None:
                await cmd("Runtime.evaluate", expression=f"document.querySelector('[data-tab={name}]').click(); window.scrollTo(0,0)")
                await asyncio.sleep(wait)

            await cmd("Runtime.enable")
            await cmd("Page.enable")
            await cmd("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=2, mobile=True)
            await cmd("Page.navigate", url=f"http://127.0.0.1:{PORT}/pair?t={settings.token}")
            await asyncio.sleep(1.5)
            await shot("status")
            await tab("files", 0.6)
            await cmd("Runtime.evaluate", expression="document.querySelector('#fs-list .fs-row-main').click()")  # Downloads
            await asyncio.sleep(0.6)
            await shot("files")
            await tab("monitor", 9)
            await shot("monitor")
            await tab("input", 0.5)
            await cmd("Runtime.evaluate", expression="document.getElementById('in-text').value='retroarch cheats'")
            await shot("input")
    finally:
        stop.set()
        anim.cancel()
        chrome.terminate()
        chrome.wait(5)
        await srv.stop()
        await runner.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
