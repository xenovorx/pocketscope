#!/usr/bin/env python3
"""Render README screenshots of the PWA from demo data (no real files or sensors).

Starts the real PocketScope server on 127.0.0.1 with a demo file root, the
Deck-like sensor fixture from the tests (values animated) and a fake input
device, then drives headless Chromium over the DevTools protocol at phone size.

Usage: ``.venv/bin/python scripts/screenshots.py`` (needs ``chromium`` on PATH).
Writes ``assets/screenshots/{status,add,files,monitor,input}.png``.

``--check DIR`` writes the README shots into DIR instead and then walks the
Phase 8a paths (hidden and protected folders, Delete → Trash → Undo,
Settings) and the Phase 9a install hub with the test suite's fake Steam and a
fake SteamGridDB (new Home, every Add wizard step for an installer and a
ready-to-play folder, resume from the banner at steps 2 and 3, Trackpad pill,
Abort from step 2, Library covers, game sheet), failing on any JS error.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))
sys.path.insert(0, str(ROOT / "tests"))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from pocketscope import steam_games as sg  # noqa: E402
from pocketscope.apps import AppManager  # noqa: E402
from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.downloads import DownloadManager  # noqa: E402
from pocketscope.files import FileManager, FileRoot  # noqa: E402
from pocketscope.flatpaks import FlatpakManager  # noqa: E402
from pocketscope.releases import ReleaseResolver  # noqa: E402
from pocketscope.jobs import JobManager  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402
from pocketscope.telemetry import TelemetryCollector, TelemetryHub  # noqa: E402
from test_apps import FakeForge, fake_elf  # noqa: E402
from test_flatpaks import FakeFlatpak  # noqa: E402
from test_input import FakeUInput, fast_input  # noqa: E402
from test_launch_options import FakeLaunchSteam  # noqa: E402
from test_steam_games import STEAMID, FakeProc, write  # noqa: E402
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


def solid_png(w: int, h: int, rgb: tuple[int, int, int]) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def svg_thumb(label: str, color: str) -> str:
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="200" height="300"><rect width="200" height="300" fill="{color}"/>'
           f'<text x="100" y="160" font-size="40" text-anchor="middle" fill="white" font-family="sans-serif">{label}</text></svg>')
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


class DemoSgdb:
    """SteamGridDB stand-in: two matches, three portraits each (drawable thumbs)."""

    enabled = True

    def __init__(self) -> None:
        self.fetched: list[str] = []

    async def search(self, query: str) -> list[dict[str, Any]]:
        return [{"id": 11, "name": "Hollow Quest", "year": 2026, "verified": True},
                {"id": 12, "name": "Hollow Quest II", "year": 2027, "verified": False}]

    async def assets(self, game_id: Any, kind: str) -> list[dict[str, Any]]:
        if kind == "icon":
            return []
        colors = ["#6C63FF", "#03C6B2", "#B5651D"]
        return [{"url": f"https://cdn2.steamgriddb.com/{kind}-{game_id}-{i}.png",
                 "thumb": svg_thumb(f"{kind[:3]} {i + 1}", colors[i])} for i in range(3)]

    async def fetch_image(self, url: str) -> tuple[bytes, str]:
        self.fetched.append(url)
        return solid_png(20, 30, (60, 50, 200) if "-1." not in url else (180, 90, 30)), "png"


class FakeClipboard:
    """In-memory clipboard stub so headless UI checks never touch Steam CEF or host clipboard."""

    def __init__(self) -> None:
        self.copied: list[str] = []

    def cli_tools(self) -> list[str]:
        return []

    async def set_text(self, text: str) -> dict[str, Any]:
        self.copied.append(text)
        return {"ok": True, "method": "fake"}


def fake_steam(home: Path, base: Path, fm: FileManager, jobs: JobManager) -> sg.SteamGames:
    """SteamGames answered by the tests' FakeSteam; the installer 'runs' 3 s
    and leaves a game .exe in its prefix; portrait artwork lands in the grid
    folder like Steam's own."""
    steam_root = home / ".local/share/Steam"
    proc = FakeProc(base / "proc")
    fake = FakeLaunchSteam(proc, steam_root)
    fake.add_steam_app(
        367520,
        "Hollow Knight",
        app_type=1,
        launch_options="",
        compat_tool="proton_11",
        compat_tool_name="Proton 11.0-3",
        last_played=500,
    )
    grid = steam_root / "userdata" / str(int(STEAMID) - sg.STEAMID64_BASE) / "config" / "grid"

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

    async def js(body: str, timeout: float = 10.0, **args: Any) -> Any:
        res = await fake.js(body, timeout=timeout, **args)
        if body is sg._JS_ART and args.get("type") == 0:
            write(grid / f"{args['appid']}p.{args['ext']}", base64.b64decode(args["data"]))
        return res

    games._js = js  # type: ignore[method-assign]
    games.steam_down = False  # type: ignore[attr-defined]
    async def guarded_js(body: str, timeout: float = 10.0, **args: Any) -> Any:
        if games.steam_down:
            raise sg.SteamError(503, "Steam is not running")
        return await js(body, timeout=timeout, **args)

    games._js = guarded_js  # type: ignore[method-assign]
    games.fake = fake  # type: ignore[attr-defined]
    games.grid = grid  # type: ignore[attr-defined]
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
    roots = [FileRoot(id="home", label="Home", path=home)]
    if check_dir:
        drive = tmp / "sd-card"
        (drive / "Games").mkdir(parents=True, exist_ok=True)
        roots.append(FileRoot(id="sd-card", label="SD Card", path=drive))
    settings = SettingsStore(tmp / "settings")
    fm = FileManager(settings=settings, roots=roots)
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
    uinput = FakeUInput()
    fake_clip = FakeClipboard()
    games = fake_steam(home, tmp, fm, jobs)
    sgdb = DemoSgdb()
    dl = DownloadManager(fm, jobs, settings, blocked=lambda _ip: False, game_check=lambda: False)
    srv = PocketScopeServer(settings, ROOT / "defaults" / "pwa", file_manager=fm, telemetry=hub,
                            virtual_input=fast_input(uinput), clipboard=fake_clip, jobs=jobs, downloads=dl,  # type: ignore[arg-type]
                            steam=games, steamgriddb=sgdb, check_updates_on_start=False)  # type: ignore[arg-type]
    mock_runner = None
    forge = None
    fake_fp = None
    if check_dir:
        write(home / "Downloads/org.test.Local.flatpakref", b"[Flatpak Ref]\nName=org.test.Local\nUrl=https://dl.flathub.org/repo/\n")
        forge = FakeForge()
        forge_app = forge.app()
        async def fh_search(request: web.Request) -> web.StreamResponse:
            body = await request.json()
            q = (body.get("query") or "").lower()
            hits = []
            if "mgba" in q or "test" in q:
                hits.append({
                    "app_id": "io.mgba.mGBA",
                    "name": "mGBA",
                    "summary": "Game Boy Advance emulator",
                    "icon": "",
                    "developer_name": "mGBA",
                    "verification_verified": True,
                    "installs_last_month": 5000,
                    "categories": ["Game"],
                    "arches": ["x86_64"],
                })
            return web.json_response({"hits": hits})
        forge_app.router.add_post("/api/v2/search", fh_search)
        mock_runner = web.AppRunner(forge_app)
        await mock_runner.setup()
        site = web.TCPSite(mock_runner, "127.0.0.1", 0)
        await site.start()
        mock_port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        forge.base = f"http://127.0.0.1:{mock_port}"
        forge.add("o/demo", "v1.0.0", {"Demo-v1-x86_64.AppImage": fake_elf(tail=b"v1")})
        port_buf = io.BytesIO()
        with zipfile.ZipFile(port_buf, "w") as zf:
            zi = zipfile.ZipInfo("PortGame/portgame")
            zi.external_attr = 0o100755 << 16
            zf.writestr(zi, fake_elf(tail=b"port"))
        forge.add("o/port", "v1.0.0", {"PortGame-Linux-x86_64.zip": port_buf.getvalue()})
        forge.releases["o/port"]["name"] = "v1.0.0"
        nv_file = tmp / "nvidia-ver"
        nv_file.write_text("620.73.04\n", encoding="ascii")
        fake_fp = FakeFlatpak(tmp)
        fake_fp.state["system"]["apps"] = ["com.valvesoftware.Steam"]
        fake_fp.state["system"]["runtimes"] = ["org.freedesktop.Platform"]
        fake_fp.state["updates"]["user"] = ["com.microsoft.Edge"]
        fake_fp.save()
        srv.apps = AppManager(
            fm, jobs, dl, tmp / "state",
            resolver=ReleaseResolver(lambda _ip: False, github_api=forge.base),
            home=home, proc_dir=str(tmp / "proc"), game_check=lambda: False,
        )
        srv.flatpaks = FlatpakManager(
            fm, jobs, steam=games, cli=fake_fp.cli(), home=home,
            nvidia_version_file=str(nv_file), api_base=f"{forge.base}/api/v2",
        )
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
            await cmd("Runtime.evaluate", expression="document.getElementById('home-add').click()")
            await asyncio.sleep(0.5)
            await shot("add")
            await cmd(
                "Runtime.evaluate",
                expression="Array.from(document.querySelectorAll('.sheet button')).find((b) => b.textContent.trim() === 'Close').click()",
            )
            await asyncio.sleep(0.4)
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
                await check_9a(js, shot, tab, home, games, sgdb, uinput)
                await check_9d(js, shot, tab, forge, fake_fp, home, games)
                await check_launch_options(js, shot, tab, games, fake_clip)
                await check_move(js, shot, tab, home, tmp / "sd-card", fm)
                if console_errors:
                    raise RuntimeError(f"console errors: {console_errors}")
                print("8a + 9a + 9d + launch_options + move check: OK, no JS errors")
    finally:
        stop.set()
        anim.cancel()
        chrome.terminate()
        chrome.wait(5)
        await srv.stop()
        await runner.cleanup()
        if mock_runner is not None:
            await mock_runner.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


async def check_move(js: Any, shot: Any, tab: Any, home: Path, drive: Path, fm: FileManager) -> None:
    """Files → Move to…: same drive with Undo, then a folder to the "SD Card"
    as a move job (the demo drives share one filesystem, so EXDEV is faked)."""
    import errno
    import os

    def expect(cond: bool, what: str) -> None:
        if not cond:
            raise AssertionError(what)
        print(f"  ok: {what}")

    write(home / "Downloads" / "Retro Pack" / "bin" / "retro.AppImage", b"\x7fELF" + b"\0" * 50_000)
    write(home / "Downloads" / "Retro Pack" / "readme.txt", b"hi")
    (home / "Downloads" / "Mods").mkdir(exist_ok=True)
    os.chmod(home / "Downloads" / "Retro Pack" / "bin" / "retro.AppImage", 0o755)
    await js(_JS_HELPERS)
    await js("document.getElementById('fs-sheet-close').click(); if (!document.getElementById('jobs-backdrop').hidden) document.getElementById('jobs-close').click(); true")
    await tab("files", 0.3)
    await js("document.querySelector('#fs-breadcrumbs button')?.click()")
    await asyncio.sleep(0.5)
    await js("__t.click('#fs-list .fs-row-main', 'Downloads')")
    await asyncio.sleep(0.5)

    # Same drive: README.txt → Home / Games, then Undo.
    await js("__t.rowMore('README.txt')")
    await asyncio.sleep(0.3)
    await js("__t.click('#fs-sheet-body button', 'Move to…')")
    await asyncio.sleep(0.6)
    expect(await js("__t.sheet()") == "Move README.txt", "Move sheet opens")
    expect("It is in this folder now" in await js("__t.sheetText()"), "same folder: hint shown")
    expect(await js("Array.from(document.querySelectorAll('#fs-sheet-body button')).find((b) => b.textContent === 'Move here').disabled"),
           "same folder: Move here disabled")
    await js("__t.click('#fs-sheet-body .dl-picker button', 'Up')")
    await asyncio.sleep(0.5)
    await js("__t.click('#fs-sheet-body .dl-picker-list button', 'Games')")
    await asyncio.sleep(0.5)
    expect("Home / Games" in await js("__t.sheetText()"), "destination shows Home / Games")
    await shot("move-sheet")
    await js("__t.click('#fs-sheet-body button', 'Move here')")
    await asyncio.sleep(0.6)
    expect((home / "Games" / "README.txt").exists() and not (home / "Downloads" / "README.txt").exists(),
           "README.txt moved to Games")
    toast = await js("document.querySelector('.toast')?.innerText || ''")
    expect("Moved “README.txt” to Home / Games" in toast, f"toast says where: {toast!r}")
    expect("README.txt" not in await js("__t.names()"), "Downloads list refreshed")
    await js("__t.click('.toast button', 'Undo')")
    await asyncio.sleep(0.6)
    expect((home / "Downloads" / "README.txt").exists(), "Undo moved it back")
    expect("README.txt" in await js("__t.names()"), "list shows it again")

    # Another drive: Retro Pack → SD Card / Games as a job.
    real_rename = fm._rename

    def exdev(src: Path, dst: Path) -> None:
        if str(dst).startswith(str(drive)):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_rename(src, dst)

    fm._rename = exdev  # type: ignore[method-assign]
    await js("__t.rowMore('Retro Pack')")
    await asyncio.sleep(0.3)
    await js("__t.click('#fs-sheet-body button', 'Move to…')")
    await asyncio.sleep(0.6)
    picker = await js("Array.from(document.querySelectorAll('#fs-sheet-body .dl-picker-list button')).map((b) => b.textContent)")
    expect(any("Mods" in b for b in picker) and not any("Retro Pack" in b for b in picker),
           f"the folder itself is not offered, its sibling is: {picker}")
    await js("(() => { const s = document.querySelector('#fs-sheet-body .dl-picker select'); s.value = 'sd-card'; s.dispatchEvent(new Event('change')); })()")
    await asyncio.sleep(0.5)
    await js("__t.click('#fs-sheet-body .dl-picker-list button', 'Games')")
    await asyncio.sleep(0.4)
    expect("SD Card / Games" in await js("__t.sheetText()"), "destination shows SD Card / Games")
    await js("__t.click('#fs-sheet-body button', 'Move here')")
    for _ in range(50):
        await asyncio.sleep(0.2)
        if (drive / "Games" / "Retro Pack").exists() and not (home / "Downloads" / "Retro Pack").exists():
            break
    fm._rename = real_rename  # type: ignore[method-assign]
    expect((drive / "Games" / "Retro Pack" / "bin" / "retro.AppImage").stat().st_size == 50_004, "copied to the SD card")
    expect(os.access(drive / "Games" / "Retro Pack" / "bin" / "retro.AppImage", os.X_OK), "AppImage still executable")
    expect(not (home / "Downloads" / "Retro Pack").exists(), "original removed")
    expect(not list(drive.rglob(".pocketscope-*")), "no staging folder left")
    await asyncio.sleep(0.4)
    expect("Retro Pack" not in await js("__t.names()"), "Downloads list refreshed after the job")
    await js("__t.click('.toast button', 'Jobs')")
    await asyncio.sleep(0.5)
    card = await js("Array.from(document.querySelectorAll('.job-card')).map((c) => c.innerText).find((t) => t.includes('Move Retro Pack')) || ''")
    expect("Moved to SD Card / Games" in card and "Cancel" not in card, f"job card done: {card!r}")
    await shot("move-job")
    await js("__t.click('.job-card button', 'Open folder')")
    await asyncio.sleep(0.6)
    expect("Retro Pack" in await js("__t.names()"), "Open folder shows it on the SD card")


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



async def check_9a(js: Any, shot: Any, tab: Any, home: Path, games: Any, sgdb: DemoSgdb, uinput: Any) -> None:
    """The install hub from the phone: Home, the Add wizard (installer and
    ready paths, resume, Trackpad pill, Abort), Library, game sheet."""
    fake = games.fake

    def expect(cond: bool, what: str) -> None:
        if not cond:
            raise AssertionError(what)
        print(f"  ok: {what}")

    async def until(expr: str, what: str, timeout: float = 10.0) -> None:
        for _ in range(int(timeout / 0.2)):
            if await js(expr):
                return
            await asyncio.sleep(0.2)
        raise AssertionError(f"timed out: {what} ({await js('__t.sheetText ? __t.sheetText() : \"\"')!r})")

    async def sheet_text() -> str:
        # Lower case: kickers and the step counter are upper-cased by CSS.
        return await js("__t.sheet() ? __t.sheetText().toLowerCase() : ''")

    async def main_text() -> str:
        # The wizard's visible words outside closed or open Advanced boxes.
        return await js(
            "(() => { const v = document.querySelector('#fs-sheet-body .wiz-view'); if (!v) return '';"
            " const c = v.cloneNode(true); c.querySelectorAll('details').forEach((d) => d.remove()); return c.textContent; })()"
        )

    async def on_top(sel: str) -> bool:
        return await js(
            f"(() => {{ const t = document.querySelector('{sel}'); if (!t) return false; const r = t.getBoundingClientRect();"
            " const e = document.elementFromPoint(r.left + r.width / 2, r.top + Math.min(10, r.height / 2));"
            " return Boolean(e && (e === t || t.contains(e))); })()"
        )

    async def close() -> None:
        await js("document.getElementById('fs-sheet-close').click()")
        await asyncio.sleep(0.3)

    def words_ok(text: str) -> bool:
        low = text.lower()
        return "prefix" not in low and "proton" not in low and "compat" not in low and "ld_preload" not in low

    await js(_JS_HELPERS)
    await tab("home", 0.8)
    txt = await js("document.getElementById('tab-home').innerText.toLowerCase()")
    expect("add a game or app" in txt and "library" in txt and "no games yet" in txt, "Home: Add button and empty Library")
    expect("get from link" in txt and "jobs" in txt, "Home: Get from link and Jobs")
    expect(not await js("Boolean(document.querySelector('.hero-card, #status-power-btn, .cap-card'))"), "no hero card or power button")
    foot = await js("document.getElementById('home-foot').textContent")
    expect(foot.startswith("Connected") and "steamdeck" in foot and "ms" in foot, f"footer line: {foot!r}")
    expect(await js("document.querySelectorAll('.tabbar .tab').length") == 4, "bottom nav keeps 4 tabs")
    await shot("9a-home-empty")
    await js("document.getElementById('home-foot').click()")
    await asyncio.sleep(0.4)
    txt = await sheet_text()
    expect("port" in txt and "8795" in txt and "refresh" in txt, "footer → Connection sheet with port and Refresh")
    await close()

    # 1. Installer, from Home.
    await js("document.getElementById('home-add').click()")
    await asyncio.sleep(0.4)
    expect("what do you want to add?" in await sheet_text(), "step 0: What do you want to add?")
    expect(await js("document.querySelector('.sheet').classList.contains('sheet-full')"), "wizard is a full-height sheet")
    await shot("9a-w0-start")
    await js("__t.click('#fs-sheet-body .opt-card', 'A game I downloaded')")
    await until("__t.sheetText().toLowerCase().includes('downloads')", "picker opens in Downloads")
    await asyncio.sleep(0.4)
    expect(await js("document.querySelector('#fs-sheet-body .st-path').textContent.trim()") == "Home / Downloads",
           "picker starts in Downloads")
    await shot("9a-w-pick")
    await js("__t.click('#fs-sheet-body .wiz-entry', 'setup_hollow_quest')")
    await until("__t.sheetText().toLowerCase().includes('this is an installer')", "step 1 says installer")
    txt = await sheet_text()
    expect("step 1 of 5" in txt and await js("__t.sheet()") == "Add Hollow Quest", "step 1 of 5, clean name in the title")
    expect("install it" in txt and "no, this is the game itself" in txt, "Install it + 'No, this is the game itself'")
    expect(not await js("document.querySelector('#fs-sheet-body details').open"), "Advanced closed")
    await shot("9a-w1-installer")
    await js("__t.click('#fs-sheet-body button', 'Install it')")
    await until("__t.sheetText().toLowerCase().includes('installing on the pc')", "step 2")
    txt = await sheet_text()
    expect("step 2 of 5" in txt and "trackpad" in txt and "abort and remove the shortcut" in txt, "step 2 parts")
    expect(words_ok(await main_text()), "step 2: no Proton/prefix words")
    await shot("9a-w2-installing")
    before = len(uinput.frames)
    await js("__t.click('#fs-sheet-body .wiz-keys button', '←')")
    await asyncio.sleep(0.4)
    await js("__t.click('#fs-sheet-body .wiz-keys button', '⇧ Tab')")
    await asyncio.sleep(0.5)
    events = [e for f in uinput.frames[before:] for e in f]
    expect((1, 105, 1) in events, "← sends the key Left (KEY_LEFT)")
    expect((1, 42, 1) in events and (1, 15, 1) in events, "⇧ Tab sends Shift+Tab")
    # Close, then resume from the banner at step 2.
    await close()
    banner = await js("document.getElementById('needs-banner').textContent")
    expect("running on the PC" in banner, f"banner while running: {banner!r}")
    await js("document.getElementById('needs-banner').click()")
    await asyncio.sleep(0.5)
    expect("installing on the pc" in await sheet_text(), "banner resumes the wizard at step 2")
    # Trackpad: Input tab + pill; the wizard waits for the user there.
    await js("__t.click('#fs-sheet-body button', 'Trackpad')")
    await asyncio.sleep(0.4)
    expect(await js("!document.getElementById('tab-input').hidden"), "Trackpad opens the Input tab")
    expect(await js("document.getElementById('wiz-pill').textContent") == "‹ Back to the install", "pill: Back to the install")
    expect(await js("document.getElementById('needs-banner').hidden"), "the pill takes the banner's place")
    expect(await on_top("#wiz-pill"), "pill is on top")
    pad = await js("(() => { const p = document.getElementById('wiz-pill').getBoundingClientRect();"
                   " const t = document.getElementById('in-pad').getBoundingClientRect(); return p.bottom <= t.top || p.top >= t.bottom; })()")
    expect(pad, "pill doesn't cover the trackpad")
    await shot("9a-pill")
    await until("document.getElementById('wiz-pill').textContent.includes('pick the game file')", "pill says finished", 12)
    expect(await js("__t.sheet()") == "", "the wizard did not jump in while on the Input tab")
    await shot("9a-pill-finished")
    await js("document.getElementById('wiz-pill').click()")
    await until("__t.sheetText().toLowerCase().includes('hollowquest.exe')", "step 3 finds the game file")
    txt = await sheet_text()
    expect("which file starts the game?" in txt and "step 3 of 5" in txt and "use this" in txt, "step 3 parts")
    expect(await js("document.getElementById('wiz-pill').hidden"), "pill gone")
    expect(not await js("document.getElementById('needs-banner').hidden"), "banner back while the install still needs the user")
    await shot("9a-w3-gamefile")
    # Close, then resume from the banner at step 3.
    await close()
    await js("document.getElementById('jobs-pill').click()")
    await asyncio.sleep(0.3)
    await js("document.getElementById('needs-banner').click()")
    await until("__t.sheetText().toLowerCase().includes('which file starts the game?')", "banner resumes at step 3")
    expect(await on_top("#fs-sheet-body"), "wizard on top of the Jobs drawer")
    await asyncio.sleep(0.6)
    await js("__t.click('#fs-sheet-body button', 'Use this')")
    await until("__t.sheetText().toLowerCase().includes('name and cover')", "step 4")
    expect(await js("document.querySelector('#fs-sheet-body input.input-text').value") == "Hollow Quest", "step 4 name")
    expect("step 4 of 5" in await sheet_text() and "finish" in await sheet_text(), "step 4 of 5 with Finish")
    await until("__t.sheetText().toLowerCase().includes('cover: hollow quest (2026)')", "top cover found by itself")
    expect(await js("Boolean(document.querySelector('.wiz-cover img'))"), "cover preview shown")
    expect(not sgdb.fetched, "nothing applied before the shortcut is finished")
    await shot("9a-w4-name")
    await js("__t.click('#fs-sheet-body button', 'Change cover')")
    await until("document.querySelectorAll('#fs-sheet-body .dl-folder').length >= 2", "cover search results")
    await js("__t.click('#fs-sheet-body .dl-folder', 'Hollow Quest (2026)')")
    await until("document.querySelectorAll('#fs-sheet-body .st-art').length === 3", "portraits listed")
    await js("document.querySelectorAll('#fs-sheet-body .st-art')[1].click()")
    await asyncio.sleep(0.3)
    await shot("9a-w4-change-cover")
    words = await main_text()
    expect(words_ok(words), "step 4: no Proton/prefix words")
    await js("__t.click('#fs-sheet-body button', 'Finish')")
    await until("__t.sheetText().toLowerCase().includes('is in your steam library')", "step 5", 12)
    appid = next(a for a, sc in fake.shortcuts.items() if "HollowQuest.exe" in sc["exe"])
    expect(fake.shortcuts[appid]["name"] == "Hollow Quest", "Finish renamed the shortcut")
    expect("https://cdn2.steamgriddb.com/capsule-11-1.png" in sgdb.fetched
           and "https://cdn2.steamgriddb.com/capsule-11-0.png" not in sgdb.fetched, "the chosen portrait was applied, not the top one")
    expect("https://cdn2.steamgriddb.com/wide-11-0.png" in sgdb.fetched, "the other kinds got the top image")
    expect((games.grid / f"{appid}p.png").exists(), "Steam got the portrait")
    expect("step 5 of 5" in await sheet_text(), "step 5 of 5")
    await until("(document.querySelector('.wiz-done-cover img') || {}).naturalWidth > 0", "done screen shows the cover")
    await shot("9a-w5-done")
    runs = fake.names().count("_JS_RUN")
    await js("__t.click('#fs-sheet-body button', 'Play now')")
    await until("__t.sheetText().toLowerCase().includes('started')", "Play now")
    expect(fake.names().count("_JS_RUN") == runs + 1 and fake.calls[-1][1]["appid"] == appid, "Play now runs the new shortcut")
    expect(await js("document.getElementById('needs-banner').hidden"), "banner gone after Finish")
    await js("__t.click('#fs-sheet-body button', 'Close')")
    await asyncio.sleep(0.3)

    # 2. Ready-to-play folder, from Files ⋯.
    await tab("files", 0.4)
    await js("document.querySelector('#fs-breadcrumbs button')?.click()")
    await asyncio.sleep(0.5)
    expect(await js("document.querySelectorAll('#fs-list .fs-ico').length") == await js("document.querySelectorAll('#fs-list .fs-row').length"),
           "Files rows have icons")
    expect(not await js("/\\b(DIR|FILE|ARC|TOR)\\b/.test(document.getElementById('fs-list').innerText)"), "no DIR/FILE badges")
    await js("__t.click('#fs-list .fs-row-main', 'Games')")
    await asyncio.sleep(0.5)
    await shot("9a-files-icons")
    await js("__t.rowMore('Hollow Quest v1.2 (GOG)')")
    await asyncio.sleep(0.3)
    await js("__t.click('#fs-sheet-body button', 'Add to Steam')")
    await until("__t.sheetText().toLowerCase().includes('ready to play')", "ready path: step 1")
    txt = await sheet_text()
    expect("step 1 of 3" in txt and "hollowquest.exe" in txt and "windows game (runs with proton)" in txt, "ready: step 1 of 3, kind line")
    await shot("9a-ready-1")
    await js("__t.click('#fs-sheet-body button', 'Next')")
    await until("__t.sheetText().toLowerCase().includes('name and cover')", "ready skips straight to name and cover")
    expect("step 2 of 3" in await sheet_text() and "add to steam" in await sheet_text(), "ready: step 2 of 3 with Add to Steam")
    await until("__t.sheetText().toLowerCase().includes('cover: ')", "ready: cover found")
    fetched = len(sgdb.fetched)
    await js("__t.click('#fs-sheet-body .wiz-cover-side button', 'No cover')")
    await asyncio.sleep(0.2)
    expect(await js("!document.querySelector('.wiz-cover img')"), "No cover shows the name tile")
    await js("__t.click('#fs-sheet-body button', 'Add to Steam')")
    await until("__t.sheetText().toLowerCase().includes('is in your steam library')", "ready: done")
    expect(len(sgdb.fetched) == fetched, "No cover: nothing applied")
    expect("step 3 of 3" in await sheet_text(), "ready: step 3 of 3")
    await shot("9a-ready-done")
    await js("__t.click('#fs-sheet-body button', 'Close')")
    await asyncio.sleep(0.3)

    # 3. Abort from step 2.
    count = len(fake.shortcuts)
    await tab("home", 0.3)
    await js("document.getElementById('home-add').click()")
    await asyncio.sleep(0.3)
    await js("__t.click('#fs-sheet-body .opt-card', 'A game I downloaded')")
    await until("__t.sheetText().toLowerCase().includes('setup_hollow_quest')", "picker again")
    await js("__t.click('#fs-sheet-body .wiz-entry', 'setup_hollow_quest')")
    await until("__t.sheetText().toLowerCase().includes('install it')", "installer again")
    await js("__t.click('#fs-sheet-body button', 'Install it')")
    await until("__t.sheetText().toLowerCase().includes('installing on the pc')", "step 2 again")
    expect(len(fake.shortcuts) == count + 1, "installer shortcut made")
    await js("__t.click('#fs-sheet-body button', 'Abort and remove the shortcut')")
    await asyncio.sleep(0.2)
    await shot("9a-w2-abort")
    await js("__t.click('#fs-sheet-body button', 'Yes, remove it')")
    await until("!__t.sheet()", "abort closes the wizard", 30)
    expect(len(fake.shortcuts) == count, "Abort removed the installer's shortcut")
    expect("aborted" in (await js("(document.querySelector('.toast') || {}).textContent || ''")).lower(), "toast says aborted")
    await until("document.getElementById('needs-banner').hidden", "no banner after Abort")

    # 4. Library and game sheet.
    await until("document.querySelectorAll('#lib-grid .lib-tile').length === 2", "Library shows both games")
    await until("Array.from(document.querySelectorAll('#lib-grid img')).some((i) => i.naturalWidth > 0)", "a cover loads in the Library")
    expect(await js("document.querySelectorAll('#lib-grid img').length") == 1, "one cover, one name tile")
    await shot("9a-home-library")
    await js("document.querySelector('#lib-grid .lib-tile img').closest('button').click()")
    await until("__t.sheetText().toLowerCase().includes('windows game')", "game sheet with kind line")
    txt = await sheet_text()
    expect("play" in txt and "change cover" in txt and "rename" in txt, "game sheet: Play, Change cover, Rename")
    expect("remove from steam" not in txt and "c: drive" not in txt, "Remove and C: drive only under the closed Advanced")
    await shot("9a-game")
    await js("document.querySelector('#fs-sheet-body details').open = true")
    await js("__t.click('#fs-sheet-body button', 'Remove from Steam')")
    await asyncio.sleep(0.3)
    expect((await js("__t.sheet()")).startswith("Remove Hollow Quest"), "Remove asks first")
    expect(not await js("document.querySelector('#fs-sheet-body input[type=checkbox]').checked"),
           "'Also delete the game's Windows files' unticked")
    expect(await on_top("#fs-sheet-body"), "confirm sheet on top")
    await shot("9a-remove")
    await close()




async def check_9d(js: Any, shot: Any, tab: Any, forge: Any, fake_fp: Any, home: Path, games: Any) -> None:
    """Phase 9d walk: AppImage/GitHub link wizard, Flathub search/install,
    Library -> Apps (NVIDIA warning, updates, rollback, grants, uninstall preview),
    and Files -> .flatpakref wizard."""
    def expect(cond: bool, what: str) -> None:
        if not cond:
            raise AssertionError(what)
        print(f"  ok: {what}")

    async def until(expr: str, what: str, timeout: float = 12.0) -> None:
        for _ in range(int(timeout / 0.2)):
            if await js(expr):
                return
            await asyncio.sleep(0.2)
        raise AssertionError(f"timed out: {what} ({await js('__t.sheetText ? __t.sheetText() : ""')!r})")

    async def sheet_text() -> str:
        return await js("__t.sheet() ? __t.sheetText().toLowerCase() : ''")

    async def main_text() -> str:
        return await js(
            "(() => { const v = document.querySelector('#fs-sheet-body .wiz-view'); if (!v) return '';"
            " const c = v.cloneNode(true); c.querySelectorAll('details').forEach((d) => d.remove()); return c.textContent; })()"
        )

    async def on_top(sel: str) -> bool:
        return await js(
            f"(() => {{ const t = document.querySelector('{sel}'); if (!t) return false; const r = t.getBoundingClientRect();"
            " const e = document.elementFromPoint(r.left + r.width / 2, r.top + Math.min(10, r.height / 2));"
            " return Boolean(e && (e === t || t.contains(e))); })()"
        )

    def words_ok(text: str) -> bool:
        low = text.lower()
        return "prefix" not in low and "proton" not in low and "compat" not in low and "ld_preload" not in low

    async def close() -> None:
        await js("document.getElementById('fs-sheet-close').click()")
        await asyncio.sleep(0.3)

    # 1. Step 0 shows all 4 cards and no forbidden jargon.
    await tab("home", 0.3)
    await js("document.getElementById('home-add').click()")
    await asyncio.sleep(0.3)
    expect(await js("document.querySelectorAll('#fs-sheet-body .opt-card').length") == 4, "step 0 has all 4 options")
    expect(words_ok(await main_text()), "step 0: clean wording")

    # 2. From a link (AppImage / GitHub): resolve -> dest visible -> install -> Add to Steam OFF by default.
    await js("__t.click('#fs-sheet-body .opt-card', 'From a link')")
    await until("__t.sheetText().toLowerCase().includes('check link')", "applink view")
    await js("(() => { const i = document.querySelector('#fs-sheet-body input[type=url]'); i.value = 'https://github.com/o/demo'; })()")
    await js("__t.click('#fs-sheet-body button', 'Check link')")
    await until("__t.sheetText().toLowerCase().includes('demo-v1-x86_64.appimage')", "resolved asset listed")
    txt = await sheet_text()
    expect("saves to ~/appimages" in txt and "change folder" in txt, "applink shows default destination folder")
    expect(await js("document.querySelector('#fs-sheet-body .card-kicker')?.textContent.trim()") == "Release v1.0.0 (v1.0.0)", "release header shows name and differing tag")
    expect(words_ok(await main_text()), "applink: clean wording")
    await shot("9d-applink")
    await js("__t.click('#fs-sheet-body button', 'Install')")
    await until("__t.sheetText().toLowerCase().includes('add to steam')", "appdone reached", 15)
    expect(not await js("document.querySelector('#fs-sheet-body input[type=checkbox]').checked"), "AppImage: Add to Steam OFF by default")
    expect(words_ok(await main_text()), "appdone: clean wording")
    await js("__t.click('#fs-sheet-body button', 'Done')")
    await until("!__t.sheet()", "appdone closes into Library -> Apps")
    await until("document.getElementById('lib-apps').innerText.toLowerCase().includes('demo')", "Demo listed in Apps")

    # 3. NVIDIA warning banner, AppImage update + rollback, and Remove sheet.
    apps_txt = await js("document.getElementById('lib-apps').innerText.toLowerCase()")
    expect("620.73.04" in apps_txt and "system apps (1)" in apps_txt, "Apps shows NVIDIA warning and System apps collapsible")
    await shot("9d-apps")
    forge.add("o/demo", "v1.1.0", {"Demo-v1.1-x86_64.AppImage": fake_elf(tail=b"v2")})
    await js("__t.click('#lib-apps .apps-sec-head button', 'Check updates')")
    await until("document.getElementById('lib-apps').innerText.toLowerCase().includes('v1.1.0')", "Apps shows available update")
    await js("__t.click('#lib-apps .app-row', 'demo')")
    await until("__t.sheetText().toLowerCase().includes('update to v1.1.0')", "App sheet shows Update")
    await js("__t.click('#fs-sheet-body button', 'Update to v1.1.0')")
    await until("document.getElementById('jobs-backdrop').hidden === false", "Jobs drawer opens for update")
    await until("!document.getElementById('jobs-list').innerText.includes('Running')", "AppImage update finished", 15)
    await js("document.getElementById('jobs-close').click()")
    await until("document.getElementById('lib-apps').innerText.toLowerCase().includes('v1.1.0')", "Apps refreshed after update")
    await js("__t.click('#lib-apps .app-row', 'demo')")
    await until("__t.sheetText().toLowerCase().includes('roll back')", "App sheet offers Roll back")
    await js("__t.click('#fs-sheet-body button', 'Roll back')")
    await until("!__t.sheet()", "Rollback closed sheet")
    await until("document.getElementById('lib-apps').innerText.toLowerCase().includes('v1.0.0')", "Apps shows v1.0.0 after rollback")

    # 3b. Tracked AppImage hides "Move the AppImage to ~/AppImages" in Add to Steam.
    await js("__t.click('#lib-apps .app-row', 'demo')")
    await until("__t.sheetText().toLowerCase().includes('add to steam')", "Tracked app sheet offers Add to Steam")
    await js("__t.click('#fs-sheet-body button', 'Add to Steam')")
    await until("__t.sheetText().toLowerCase().includes('ready to play')", "Wizard found step opens for tracked AppImage")
    await js("document.querySelector('#fs-sheet-body details.st-advanced')?.setAttribute('open', 'open')")
    expect("move the appimage" not in await sheet_text(), "Tracked AppImage hides Move to ~/AppImages")
    await close()

    # 3c. Remove tracked AppImage with .prev + Trash -> Undo restores BOTH files.
    app_mains = list((home / "AppImages").glob("*.AppImage"))
    expect(len(app_mains) == 1, "Exactly one AppImage in ~/AppImages before Remove")
    app_main = app_mains[0]
    app_prev = app_main.with_name(app_main.name + ".prev")
    expect(app_main.exists() and app_prev.exists(), "Main AppImage and .prev both exist before Remove")
    await js("__t.click('#lib-apps .app-row', 'demo')")
    await until("__t.sheetText().toLowerCase().includes('remove')", "Tracked app sheet shows Remove")
    await js("__t.click('#fs-sheet-body button', 'Remove')")
    await until("__t.sheetText().toLowerCase().includes('move the app')", "Remove confirm opens")
    await js("(() => { const b = document.querySelector('#fs-sheet-body input[type=checkbox]'); b.checked = true; b.dispatchEvent(new Event('change')); })()")
    await js("__t.click('#fs-sheet-body button', 'Remove app')")
    await until("Boolean(document.querySelector('.toast .toast-btn'))", "Undo toast appears after app remove")
    toast_txt = await js("document.querySelector('.toast .toast-text')?.textContent.toLowerCase() || ''")
    expect("removed" in toast_txt and "trash" in toast_txt, "Remove undo toast uses honest wording")
    expect(not app_main.exists() and not app_prev.exists(), "Main AppImage and .prev both moved to Trash")
    await js("document.querySelector('.toast .toast-btn').click()")
    await until("!document.querySelector('.toast')", "App remove Undo toast closes")
    expect(app_main.exists() and app_prev.exists(), "Undo restored both main AppImage and .prev")

    # 4. From Flathub: search -> install -> Add to Steam OFF by default -> Done.
    await js("document.getElementById('home-add').click()")
    await asyncio.sleep(0.3)
    await js("__t.click('#fs-sheet-body .opt-card', 'From Flathub')")
    await until("__t.sheetText().toLowerCase().includes('install from flathub')", "Flathub view")
    await js("(() => { const i = document.querySelector('#fs-sheet-body input[type=search]'); i.value = 'mgba'; })()")
    await js("__t.click('#fs-sheet-body button', 'Search')")
    await until("__t.sheetText().toLowerCase().includes('mgba')", "Flathub hit rendered")
    expect(words_ok(await main_text()), "Flathub: clean wording")
    await shot("9d-flathub")
    await js("__t.click('#fs-sheet-body .apps-list button', 'Install')")
    await until("__t.sheetText().toLowerCase().includes('add to steam')", "flatpakdone reached", 15)
    expect(not await js("document.querySelector('#fs-sheet-body input[type=checkbox]').checked"), "Flatpak: Add to Steam OFF by default")
    expect(words_ok(await main_text()), "flatpakdone: clean wording")
    await js("__t.click('#fs-sheet-body button', 'Done')")
    await until("!__t.sheet()", "flatpakdone closes into Apps")
    await until("document.getElementById('lib-apps').innerText.toLowerCase().includes('mgba')", "mGBA listed in user Flatpaks")

    # 5. Flatpak sheet: Folder access blocks Home root, allows drive root, grants/revokes + Uninstall preview.
    await js("__t.click('#lib-apps .app-row', 'mgba')")
    await until("__t.sheetText().toLowerCase().includes('folder access')", "Flatpak sheet opens")
    await js("__t.click('#fs-sheet-body button', 'Grant folder access')")
    await until("__t.sheetText().toLowerCase().includes('downloads')", "Grant folder picker loads")
    expect(await js("Array.from(document.querySelectorAll('#fs-sheet-body button')).find(b => b.textContent.trim() === 'Grant access')?.disabled === true"), "Grant access disabled at Home root")
    await js("(() => { const s = document.querySelector('#fs-sheet-body select.select'); s.value = 'sd-card'; s.dispatchEvent(new Event('change')); })()")
    await until("Array.from(document.querySelectorAll('#fs-sheet-body button')).find(b => b.textContent.trim() === 'Grant access')?.disabled === false", "Grant access enabled at drive top folder")
    await js("__t.click('#fs-sheet-body button', 'Grant access')")
    await until("Boolean(document.querySelector('#fs-sheet-body .grant-row button'))", "Drive top folder grant shown in overrides")
    await js("__t.click('#fs-sheet-body .grant-row button', 'Revoke')")
    await until("__t.sheetText().toLowerCase().includes('no extra folder grants')", "Revoke removed drive grant")
    await js("__t.click('#fs-sheet-body button', 'Grant folder access')")
    await until("__t.sheetText().toLowerCase().includes('downloads')", "Grant folder picker reloads")
    await js("__t.click('#fs-sheet-body .dl-folder', 'Downloads')")
    await asyncio.sleep(0.2)
    await js("__t.click('#fs-sheet-body button', 'Grant access')")
    await until("Boolean(document.querySelector('#fs-sheet-body .grant-row button'))", "Granted folder shown in overrides")
    await js("__t.click('#fs-sheet-body .grant-row button', 'Revoke')")
    await until("__t.sheetText().toLowerCase().includes('no extra folder grants')", "Revoke removed grant")
    await js("__t.click('#fs-sheet-body button', 'Uninstall')")
    await until("__t.sheetText().toLowerCase().includes('uninstall')", "Uninstall confirm opens")
    expect(await on_top("#fs-sheet-body"), "Uninstall sheet on top")
    await close()

    # 6. Files ... on .flatpakref opens the Flatpak install wizard.
    await tab("files", 0.4)
    await js("document.querySelector('#fs-breadcrumbs button')?.click()")
    await until("document.getElementById('fs-list').innerText.includes('Downloads')", "Files back at Home")
    await js("__t.click('#fs-list .fs-row-main', 'Downloads')")
    await until("document.getElementById('fs-list').innerText.includes('org.test.Local.flatpakref')", ".flatpakref visible")
    await js("__t.rowMore('org.test.Local.flatpakref')")
    await asyncio.sleep(0.3)
    await js("__t.click('#fs-sheet-body button', 'Install Flatpak')")
    await until("__t.sheetText().toLowerCase().includes('install flatpak file')", "Files -> Install Flatpak wizard")
    expect(await on_top("#fs-sheet-body"), "Flatpak local wizard on top")
    await close()

    # 7. Port install with Steam off offers "Keep in Apps only" + Try again (no game picker).
    await tab("home", 0.3)
    games.steam_down = True
    try:
        await js("document.getElementById('home-add').click()")
        await asyncio.sleep(0.3)
        await js("__t.click('#fs-sheet-body .opt-card', 'From a link')")
        await until("__t.sheetText().toLowerCase().includes('check link')", "Port applink view")
        await js("(() => { const i = document.querySelector('#fs-sheet-body input[type=url]'); i.value = 'https://github.com/o/port'; })()")
        await js("__t.click('#fs-sheet-body button', 'Check link')")
        await until("__t.sheetText().toLowerCase().includes('portgame-linux-x86_64.zip')", "Port archive resolved")
        kicker = await js("document.querySelector('#fs-sheet-body .card-kicker')?.textContent.trim()")
        expect(kicker == "v1.0.0", f"release header avoids duplicate tag when name === tag ({kicker!r})")
        await js("__t.click('#fs-sheet-body button', 'Install')")
        await until("__t.sheetText().toLowerCase().includes('keep in apps only')", "Port with Steam off offers Keep in Apps only", 15)
        stxt = await sheet_text()
        expect("was installed and saved in apps" in stxt and "try again" in stxt and "pick something else" not in stxt, "Port Steam-off explains install succeeded without game picker")
        expect(words_ok(await main_text()), "port Steam-off: clean wording")
        await js("__t.click('#fs-sheet-body button', 'Keep in Apps only')")
        await until("__t.sheetText().toLowerCase().includes('add to steam')", "Keep in Apps only opens appdone")
        await js("__t.click('#fs-sheet-body button', 'Done')")
        await until("!__t.sheet()", "Port appdone closes into Apps")
        await until("document.getElementById('lib-apps').innerText.toLowerCase().includes('port')", "Port listed in Apps")
    finally:
        games.steam_down = False


async def check_launch_options(js: Any, shot: Any, tab: Any, games: Any, fake_clip: FakeClipboard) -> None:
    def expect(cond: bool, what: str) -> None:
        if not cond:
            raise AssertionError(what)
        print(f"  ok: {what}")

    async def until(expr: str, what: str, timeout: float = 8.0) -> None:
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            if await js(f"Boolean({expr})"):
                print(f"  ok: {what}")
                return
            await asyncio.sleep(0.1)
        raise AssertionError(f"timed out waiting for: {what}")

    fake = games.fake
    await tab("input", 0.3)

    # 1. Chip toggling & WINEDLLOVERRIDES merge + clean removal without bare %command%
    await js("document.querySelector('[data-lo-chip=\"bepinex-proton\"]').click()")
    expect(
        await js("document.getElementById('in-lo-input').value") == 'WINEDLLOVERRIDES="winhttp=n,b" %command%',
        "BepInEx (Proton) chip sets WINEDLLOVERRIDES",
    )
    await js("document.querySelector('[data-lo-chip=\"add-dll\"]').click()")
    await js("(() => { const i = document.getElementById('in-lo-dll-input'); i.value = 'dinput8'; document.getElementById('in-lo-dll-add').click(); })()")
    expect(
        await js("document.getElementById('in-lo-input').value") == 'WINEDLLOVERRIDES="winhttp=n,b;dinput8=n,b" %command%',
        "+ DLL merges dinput8=n,b into WINEDLLOVERRIDES",
    )
    await js("document.querySelector('[data-lo-chip=\"mangohud\"]').click()")
    expect(
        await js("document.getElementById('in-lo-input').value") == 'WINEDLLOVERRIDES="winhttp=n,b;dinput8=n,b" mangohud %command%',
        "MangoHud chip adds wrapper before %command%",
    )
    await js("document.querySelector('[data-lo-chip=\"bepinex-proton\"]').click()")
    await js("document.querySelector('[data-lo-chip=\"mangohud\"]').click()")
    await js("(() => { const i = document.getElementById('in-lo-input'); i.value = ''; i.dispatchEvent(new Event('input')); })()")
    await js("document.querySelector('[data-lo-chip=\"mangohud\"]').click()")
    await js("document.querySelector('[data-lo-chip=\"mangohud\"]').click()")
    expect(
        await js("document.getElementById('in-lo-input').value") == "",
        "Toggling off last wrapper leaves empty string (never bare %command%)",
    )

    # 2. Bare %command% warning + Fix button
    await js("(() => { const i = document.getElementById('in-lo-input'); i.value = '%command% -dx11'; i.dispatchEvent(new Event('input')); })()")
    await until("!document.getElementById('in-lo-warn').hidden", "Bare %command% warning shown")
    expect(await js("document.getElementById('in-lo-apply-steam').disabled === true"), "Save to Steam disabled on bare %command%")
    await js("document.getElementById('in-lo-fix').click()")
    expect(await js("document.getElementById('in-lo-input').value") == "-dx11", "Fix strips bare leading %command%")
    await until("document.getElementById('in-lo-warn').hidden", "Warning hides after Fix")

    # 3. Saved preset + Add standalone -> apply -> delete (without overwriting main box until tapped)
    await js("document.getElementById('in-lo-save-toggle').click()")
    expect(
        await js("document.getElementById('in-lo-save-value').value") == "-dx11",
        "+ Add pre-fills launch options field from main box when valid",
    )
    await js("(() => { document.getElementById('in-lo-save-label').value = 'HDR + NVAPI'; document.getElementById('in-lo-save-value').value = 'DXVK_HDR=1 PROTON_ENABLE_NVAPI=1 %command%'; })()")
    await js("document.getElementById('in-lo-save-btn').click()")
    await until("document.querySelectorAll('#in-lo-saved .lo-saved-pill').length === 1", "Saved preset appears")
    expect(
        await js("document.getElementById('in-lo-input').value") == "-dx11",
        "Main box stays untouched after adding standalone preset",
    )
    await js("document.getElementById('in-lo-clear-steam').click()")
    await js("document.querySelector('#in-lo-saved .lo-saved-apply').click()")
    expect(
        await js("document.getElementById('in-lo-input').value") == "DXVK_HDR=1 PROTON_ENABLE_NVAPI=1 %command%",
        "Tapping saved preset applies it",
    )
    await js("document.querySelector('#in-lo-saved .lo-saved-del').click()")
    await js("document.querySelector('#in-lo-saved .lo-saved-del').click()")
    await until("document.querySelectorAll('#in-lo-saved .lo-saved-pill').length === 0", "Two-tap delete removes saved preset")

    # 4. To Steam game: pick Hollow Knight, toggle chip, Save to Steam
    await js("document.getElementById('in-lo-pick').click()")
    await until("document.querySelectorAll('#fs-sheet-body .app-row').length >= 1", "Steam app picker lists installed games")
    await js("__t.click('#fs-sheet-body .app-row', 'Hollow Knight')")
    await until("document.getElementById('in-lo-pick-name').textContent.includes('Hollow Knight')", "Hollow Knight selected")
    await until("document.getElementById('in-lo-status').textContent === 'Loaded'", "Hollow Knight's options loaded")
    await js("document.getElementById('in-lo-clear-steam').click()")
    await js("document.querySelector('[data-lo-chip=\"bepinex-proton\"]').click()")
    await js("document.getElementById('in-lo-apply-steam').click()")
    await until("document.getElementById('in-lo-status').textContent.includes('Saved')", "Saved to Steam status shown")
    expect(
        fake.apps[367520]["launch_options"] == 'WINEDLLOVERRIDES="winhttp=n,b" %command%',
        "Hollow Knight launch options updated in FakeSteam",
    )

    # 4b. A pick whose load fails must not leave the old game selected
    # (Save to Steam would otherwise write to Hollow Knight).
    await js("document.getElementById('in-lo-pick').click()")
    await until("document.querySelectorAll('#fs-sheet-body .app-row').length >= 1", "picker lists games again")
    hk = fake.apps.pop(367520)
    await js("__t.click('#fs-sheet-body .app-row', 'Hollow Knight')")
    await until("document.getElementById('in-lo-pick-name').textContent.includes('Choose a game')", "failed load resets the game label")
    expect(await js("document.getElementById('in-lo-apply-steam').disabled === true"), "Save to Steam disabled after a failed load")
    fake.apps[367520] = hk
    await js("document.getElementById('in-lo-pick').click()")
    await until("document.querySelectorAll('#fs-sheet-body .app-row').length >= 1", "picker lists games a third time")
    await js("__t.click('#fs-sheet-body .app-row', 'Hollow Knight')")
    await until("document.getElementById('in-lo-status').textContent === 'Loaded'", "Hollow Knight loads again")

    # 5. To Text box: Put in Text and Insert & Paste
    await js("document.querySelector('[data-lo-mode=\"text\"]').click()")
    await until("document.getElementById('in-lo-game-row').hidden === true", "Text mode hides game picker")
    await js("document.getElementById('in-lo-insert-text').click()")
    expect(
        await js("document.getElementById('in-text').value") == 'WINEDLLOVERRIDES="winhttp=n,b" %command%',
        "Put in Text fills main Text box",
    )
    await js("document.getElementById('in-lo-insert-paste').click()")
    await until("document.getElementById('in-lo-status').textContent.includes('Pasted')", "Insert & Paste sends clipboard")
    expect(
        bool(fake_clip.copied) and fake_clip.copied[-1] == 'WINEDLLOVERRIDES="winhttp=n,b" %command%',
        "FakeClipboard captured Insert & Paste string",
    )

    # 6. Library -> Game sheet -> Advanced -> Launch options...
    await tab("home", 0.4)
    await js("document.querySelector('#lib-grid .lib-tile').click()")
    await until("__t.sheetText().toLowerCase().includes('advanced')", "Game sheet opens")
    await js("__t.click('#fs-sheet-body summary', 'Advanced')")
    await until("Array.from(document.querySelectorAll('#fs-sheet-body button')).some(b => b.textContent.includes('Launch options'))", "Launch options button visible in Advanced")
    await js("__t.click('#fs-sheet-body button', 'Launch options')")
    await until("!document.getElementById('tab-input').hidden", "Launch options... switches to Input tab")
    await until("document.getElementById('in-lo-status').textContent.includes('Loaded')", "Selected shortcut loads into Launch Options card")
    await shot("input-launch-options")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
