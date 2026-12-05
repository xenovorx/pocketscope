#!/usr/bin/env python3
"""Render README screenshots of the PWA from demo data (no real files or sensors).

Starts the real PocketScope server on 127.0.0.1 with a demo file root, the
Deck-like sensor fixture from the tests (values animated) and a fake input
device, then drives headless Chromium over the DevTools protocol at phone size.

Usage: ``.venv/bin/python scripts/screenshots.py`` (needs ``chromium`` on PATH).
Writes ``assets/screenshots/{status,files,monitor,input}.png``.

``--check DIR`` writes the README shots into DIR instead and then walks the
Phase 8a paths with the test suite's fake Steam (hidden and protected
folders, Delete → Trash → Undo, Settings, an installer ticked by itself, the
"Needs you" banner opening the Finish sheet), failing on any JS error.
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
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))
sys.path.insert(0, str(ROOT / "tests"))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from pocketscope import steam_games as sg  # noqa: E402
from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.files import FileManager, FileRoot  # noqa: E402
from pocketscope.jobs import JobManager  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402
from pocketscope.telemetry import TelemetryCollector, TelemetryHub  # noqa: E402
from test_input import FakeUInput, fast_input  # noqa: E402
from test_steam_games import FakeProc, FakeSteam, write  # noqa: E402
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
    # What a real home has: dot folders (hidden by default), Decky's
    # homebrew and Steam (protected), a downloaded game and its installer.
    for d in (".cache/mesa", ".config/retroarch", ".ssh", ".local/share/Steam/steamapps/common",
              ".local/share/Steam/steamapps/compatdata", ".local/share/Steam/userdata", "homebrew/plugins"):
        (home / d).mkdir(parents=True, exist_ok=True)
    (home / ".steam").mkdir(exist_ok=True)
    if not (home / ".steam" / "steam").is_symlink():
        (home / ".steam" / "steam").symlink_to(home / ".local/share/Steam")
    write(home / "Games" / "Hollow Quest v1.2 (GOG)" / "HollowQuest.exe", b"MZ" + b"\0" * 4000)
    write(home / "Downloads" / "setup_hollow_quest_v1.2_(67890).exe", b"MZ" + b"\0" * 9000)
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


def fake_steam(home: Path, base: Path, fm: FileManager, jobs: JobManager) -> sg.SteamGames:
    """SteamGames answered by the tests' FakeSteam; the installer 'runs' 3 s
    and leaves a game .exe in its prefix."""
    steam_root = home / ".local/share/Steam"
    proc = FakeProc(base / "proc")
    fake = FakeSteam(proc, steam_root)

    async def on_run(appid: int) -> None:
        await asyncio.sleep(0.3)
        proc.set_running(appid, True)
        write(steam_root / f"steamapps/compatdata/{appid}/pfx/drive_c/GOG Games/Hollow Quest/HollowQuest.exe",
              b"MZ" + b"\0" * 2_000_000)
        await asyncio.sleep(3)
        proc.set_running(appid, False)

    fake.on_run = on_run
    games = sg.SteamGames(fm, jobs, steam_root=steam_root, home=home, proc_dir=str(proc.dir),
                          poll_interval=0.1, start_timeout=5)
    games._js = fake.js  # type: ignore[method-assign]
    return games


# Small DOM helpers for the check flow (click by visible text, read state).
_JS_HELPERS = r"""
window.__t = {
  click(sel, text) {
    const els = Array.from(document.querySelectorAll(sel)).filter((e) => e.offsetParent !== null || e === document.body);
    const hit = els.find((e) => (e.textContent || "").trim().includes(text));
    if (!hit) throw new Error(`no ${sel} with text ${text}`);
    hit.click();
    return true;
  },
  rowMore(name) {
    const row = Array.from(document.querySelectorAll("#fs-list .fs-row")).find(
      (r) => r.querySelector(".fs-name").textContent.trim() === name);
    if (!row) throw new Error(`no row ${name}`);
    row.querySelector(".fs-more").click();
    return true;
  },
  names() { return Array.from(document.querySelectorAll("#fs-list .fs-name")).map((n) => n.textContent.trim()); },
  locked() { return Array.from(document.querySelectorAll("#fs-list .fs-lock")).map((n) => n.parentNode.textContent.trim()); },
  sheet() { return document.getElementById("fs-sheet-backdrop").hidden ? "" : document.getElementById("fs-sheet-title").textContent; },
  sheetText() { return document.getElementById("fs-sheet-body").innerText; },
};
true
"""


async def main() -> int:
    check_dir = Path(sys.argv[sys.argv.index("--check") + 1]).resolve() if "--check" in sys.argv else None
    if not shutil.which("chromium"):
        print("chromium not found", file=sys.stderr)
        return 1
    out = check_dir or OUT
    out.mkdir(parents=True, exist_ok=True)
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
    jobs = JobManager(tmp / "state")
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
                            virtual_input=fast_input(FakeUInput()), jobs=jobs,
                            steam=fake_steam(home, tmp, fm, jobs))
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
            console_errors: list[str] = []

            async def cmd(method: str, **params):
                nonlocal seq
                seq += 1
                my = seq
                await ws.send_json({"id": my, "method": method, "params": params})
                while True:
                    m = await ws.receive_json()
                    if m.get("method") == "Runtime.exceptionThrown":
                        raise RuntimeError(json.dumps(m["params"]["exceptionDetails"])[:500])
                    if m.get("method") == "Runtime.consoleAPICalled" and m["params"].get("type") == "error":
                        console_errors.append(json.dumps(m["params"].get("args"))[:300])
                    if m.get("id") == my:
                        return m.get("result", {})

            async def shot(name: str) -> None:
                res = await cmd("Page.captureScreenshot", format="png")
                (out / f"{name}.png").write_bytes(base64.b64decode(res["data"]))
                print(f"wrote {out / name}.png")

            async def js(expr: str) -> Any:
                res = await cmd("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
                if "exceptionDetails" in res:
                    raise RuntimeError(f"{expr}: {json.dumps(res['exceptionDetails'])[:400]}")
                return res.get("result", {}).get("value")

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
            if check_dir:
                await check_8a(js, shot, tab, home)
                if console_errors:
                    raise RuntimeError(f"console errors: {console_errors}")
                print("8a check: OK, no JS errors")
    finally:
        stop.set()
        anim.cancel()
        chrome.terminate()
        chrome.wait(5)
        await srv.stop()
        await runner.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


async def check_8a(js: Any, shot: Any, tab: Any, home: Path) -> None:
    def expect(cond: bool, what: str) -> None:
        if not cond:
            raise AssertionError(what)
        print(f"  ok: {what}")

    await js(_JS_HELPERS)
    # Home tab label; dot folders hidden, homebrew locked.
    expect(await js("document.querySelector('[data-tab=home]').textContent.trim()") == "Home", "bottom tab says Home")
    await tab("files", 0.3)
    await js("document.querySelector('.crumb, #fs-breadcrumbs button')?.click()")
    await asyncio.sleep(0.6)
    names = await js("__t.names()")
    expect(not any(n.startswith(".") for n in names), f"no dot folders in Home: {names}")
    expect("homebrew" in (await js("__t.locked()")), "homebrew shows a lock")
    expect(await js("document.getElementById('fs-download-btn').textContent.trim()") == "Get from link",
           "toolbar says Get from link")
    toolbar_h = await js("document.querySelector('.fs-toolbar').getBoundingClientRect().height")
    expect(toolbar_h < 110, f"toolbar is two tidy rows ({toolbar_h:.0f}px)")
    await shot("8a-files-home")
    await js("__t.rowMore('homebrew')")
    await asyncio.sleep(0.3)
    txt = await js("__t.sheetText()")
    expect("protects" in txt and "Delete" not in txt and "Rename" not in txt, "protected folder: no Rename/Delete")
    await shot("8a-protected")
    await js("document.getElementById('fs-sheet-close').click()")
    # Delete → Trash → Undo.
    await js("__t.click('#fs-list .fs-row-main', 'Downloads')")
    await asyncio.sleep(0.5)
    await js("__t.rowMore('README.txt')")
    await asyncio.sleep(0.3)
    expect("Save to phone" in await js("__t.sheetText()"), "file menu says Save to phone")
    await js("__t.click('#fs-sheet-body button', 'Delete')")
    await asyncio.sleep(0.3)
    await shot("8a-delete-sheet")
    await js("__t.click('#fs-sheet-body button', 'Move to Trash')")
    await asyncio.sleep(0.6)
    expect(not (home / "Downloads/README.txt").exists(), "README.txt moved out")
    expect((home / ".local/share/Trash/files/README.txt").exists(), "README.txt in the Trash")
    await shot("8a-undo-toast")
    await js("__t.click('.toast button', 'Undo')")
    await asyncio.sleep(0.6)
    expect((home / "Downloads/README.txt").exists(), "Undo brought README.txt back")
    expect("README.txt" in await js("__t.names()"), "list shows it again")
    # Trash something for the Settings size line.
    await js("__t.rowMore('save-backup.zip')")
    await asyncio.sleep(0.3)
    await js("__t.click('#fs-sheet-body button', 'Delete')")
    await asyncio.sleep(0.2)
    await js("__t.click('#fs-sheet-body button', 'Move to Trash')")
    await asyncio.sleep(0.5)
    # Add to Steam on the installer: box ticked by itself, clean name.
    await js("__t.rowMore('setup_hollow_quest_v1.2_(67890).exe')")
    await asyncio.sleep(0.3)
    expect("Run in a game" not in await js("__t.sheetText()"), "no Run-in-prefix in the Files menu")
    await js("__t.click('#fs-sheet-body button', 'Add to Steam')")
    await asyncio.sleep(1.2)
    expect(await js("document.querySelector('#fs-sheet-body input.input-text').value") == "Hollow Quest",
           "name comes out clean")
    expect(await js("document.querySelector('#fs-sheet-body .in-check input').checked"), "installer box ticked")
    expect("Start the installer" in await js("__t.sheetText()"), "button says Start the installer")
    await shot("8a-add-installer")
    await js("__t.click('#fs-sheet-body button', 'Start the installer')")
    await asyncio.sleep(1.2)
    await js("document.getElementById('jobs-close').click()")
    banner = await js("document.getElementById('needs-banner').hidden ? '' : document.getElementById('needs-banner').textContent")
    expect("installer is running" in banner, f"banner while running: {banner!r}")
    await tab("monitor", 0.3)
    await shot("8a-banner-running")
    for _ in range(40):
        banner = await js("document.getElementById('needs-banner').textContent")
        if "Pick the game file" in banner:
            break
        await asyncio.sleep(0.25)
    expect("Pick the game file" in banner, f"banner at pick_exe: {banner!r}")
    await shot("8a-banner-pick")
    # A reload still shows it (jobs load at page start).
    await js("location.reload()")
    await asyncio.sleep(1.5)
    await js(_JS_HELPERS)
    expect("Pick the game file" in await js("document.getElementById('needs-banner').textContent"),
           "banner back right after a reload")
    await js("document.getElementById('jobs-pill').click()")
    await asyncio.sleep(0.3)
    await js("document.getElementById('needs-banner').click()")
    await asyncio.sleep(1.0)
    expect((await js("__t.sheet()")).startswith("Finish"), "banner opens the Finish sheet")
    on_top = await js(
        "(() => { const r = document.querySelector('#fs-sheet-body').getBoundingClientRect();"
        " const e = document.elementFromPoint(r.left + r.width / 2, r.top + 10);"
        " return Boolean(e && e.closest('#fs-sheet-backdrop')); })()"
    )
    expect(on_top, "Finish sheet is on top (Jobs drawer closed)")
    txt = await js("__t.sheetText()")
    expect("Use this file" in txt and "C: drive" in txt, "Finish sheet words")
    await shot("8a-finish")
    await js("__t.click('#fs-sheet-body button', 'Use this file')")
    await asyncio.sleep(1.0)
    expect(await js("document.getElementById('needs-banner').hidden"), "banner gone after Finish")
    await js("document.getElementById('fs-sheet-close').click()")
    # Settings: switch + trash size; switch on → dot folders back.
    await tab("files", 0.3)
    await js("document.getElementById('settings-btn').click()")
    await asyncio.sleep(1.0)
    txt = await js("__t.sheetText()")
    expect("Show hidden files" in txt and "Trash: 1 item" in txt, "Settings: switch and trash size")
    await shot("8a-settings")
    await js("__t.click('#fs-sheet-body label', 'Show hidden files')")
    await js("__t.click('#fs-sheet-body button', 'Save')")
    await asyncio.sleep(0.8)
    await js("document.getElementById('fs-sheet-close').click()")
    await js("document.querySelector('#fs-breadcrumbs button')?.click()")
    await asyncio.sleep(0.6)
    names = await js("__t.names()")
    expect(".config" in names and ".local" in names, "switch shows dot folders")
    expect(".local" in await js("__t.locked()"), ".local is locked (Steam inside)")
    await shot("8a-files-hidden-on")
    # Steam games → shortcut: Advanced box, no "· prefix".
    await tab("home", 0.3)
    await js("document.querySelector('[data-steam-shortcuts]').click()")
    await asyncio.sleep(1.0)
    expect("prefix" not in await js("__t.sheetText()"), "shortcut list without '· prefix'")
    await js("__t.click('#fs-sheet-body button', 'Hollow Quest')")
    await asyncio.sleep(1.0)
    txt = await js("__t.sheetText()")
    expect("Advanced" in txt and "Run a patch" not in txt, "Run a patch… hidden under a closed Advanced")
    await shot("8a-shortcut")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
