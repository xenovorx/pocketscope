"""Phase 7: Steam shortcuts, installer repoint, prefixes and SteamGridDB."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "py_modules"))

from pocketscope import steam_games as sg  # noqa: E402
from pocketscope import steamgriddb as sgdb_mod  # noqa: E402
from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.files import FileError, FileManager, FileRoot  # noqa: E402
from pocketscope.jobs import JobManager  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402
from pocketscope.steam_cef import SteamError  # noqa: E402
from pocketscope.steamgriddb import SteamGridDB, allowed_image_url  # noqa: E402

JS_NAMES = {getattr(sg, n): n for n in dir(sg) if n.startswith("_JS_")}
STEAMID = str(sg.STEAMID64_BASE + 4242)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def write(path: Path, data: bytes = b"x", mode: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mode is not None:
        path.chmod(mode)
    return path


class FakeProc:
    """A /proc with Steam's reaper processes switched on and off by appid."""

    def __init__(self, base: Path) -> None:
        self.dir = base
        self.dir.mkdir(parents=True, exist_ok=True)
        self._pid = 100

    def set_running(self, appid: int, on: bool) -> None:
        for p in self.dir.iterdir():
            if (p / "appid").exists() and (p / "appid").read_text() == str(appid):
                shutil.rmtree(p)
        if on:
            self._pid += 1
            d = self.dir / str(self._pid)
            d.mkdir()
            args = ["/home/u/.local/share/Steam/ubuntu12_32/reaper", "SteamLaunch", f"AppId={appid}", "--", "x"]
            (d / "cmdline").write_bytes(b"\x00".join(a.encode() for a in args) + b"\x00")
            (d / "appid").write_text(str(appid))


class FakeSteam:
    """Stands in for ``SteamGames._js``: each JS snippet is answered in Python."""

    def __init__(self, proc: FakeProc, steam_root: Path) -> None:
        self.proc = proc
        self.steam_root = steam_root
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.shortcuts: dict[int, dict[str, Any]] = {}
        self.next_id = 3_000_000_001
        self.on_run: Any = None
        self.stop_mode = "polite"  # "polite": TerminateApp stops it; "force": only force does; "never"
        self.tools_fail = False
        self.add_fails = False

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]

    def add_existing(self, appid: int, name: str, exe: str, tool: str = "") -> None:
        self.shortcuts[appid] = {
            "appid": appid,
            "name": name,
            "exe": f'"{exe}"',
            "start_dir": str(Path(exe).parent) + "/",
            "launch_options": "",
            "compat_tool": tool,
            "compat_tool_name": tool,
        }

    async def js(self, body: str, timeout: float = 10.0, **args: Any) -> Any:
        name = JS_NAMES[body]
        self.calls.append((name, args))
        if name == "_JS_STATUS":
            return {"steamid": STEAMID, "apps": True}
        if name == "_JS_COMPAT_TOOLS":
            if self.tools_fail:
                raise SteamError(502, "Steam: Error: compat tool list unavailable")
            return {
                "tools": [
                    {"name": "GE-Proton11-16-x86_64", "display_name": "GE-Proton11-16-x86_64"},
                    {"name": "proton_11", "display_name": "Proton 11.0-3", "is_default": True},
                    {"name": "proton_5", "display_name": "Proton 5.0-10", "is_legacy": True},
                    {"name": "steamlinuxruntime_sniper", "display_name": "SLR 3.0", "is_incompatible": True},
                    {"name": "steamlinuxruntime", "display_name": "SLR 1.0"},
                ]
            }
        if name == "_JS_LIST":
            return [{"appid": a, "name": s["name"], "last_played": s.get("last_played", 0)} for a, s in self.shortcuts.items()]
        if name == "_JS_GET":
            if args["appid"] not in self.shortcuts:
                raise SteamError(502, f"Steam: Error: Not a non-Steam shortcut: {args['appid']}")
            return dict(self.shortcuts[args["appid"]])
        if name == "_JS_CHECK":
            if args["appid"] not in self.shortcuts:
                raise SteamError(502, f"Steam: Error: Not a non-Steam shortcut: {args['appid']}")
            return True
        if name == "_JS_ADD":
            if self.add_fails:
                raise SteamError(503, "Steam CEF unreachable (ClientConnectorError)")
            tool = args["compat_tool"] or ("proton_11" if args.get("default_tool") else "")
            appid = self.next_id
            self.next_id += 1
            self.shortcuts[appid] = {
                "appid": appid,
                "name": args["name"],
                "exe": f'"{args["exe"]}"',
                "start_dir": args["start_dir"] + "/",
                "launch_options": args["launch_options"],
                "compat_tool": tool,
                "compat_tool_name": tool,
            }
            return dict(self.shortcuts[appid])
        if name == "_JS_REPOINT":
            if args["appid"] not in self.shortcuts:
                raise SteamError(502, f"Steam: Error: Not a non-Steam shortcut: {args['appid']}")
            sc = self.shortcuts[args["appid"]]
            if args.get("exe"):
                sc["exe"] = f'"{args["exe"]}"'
            if args.get("start_dir"):
                sc["start_dir"] = args["start_dir"]
            if args.get("name"):
                sc["name"] = args["name"]
            return dict(sc)
        if name == "_JS_RUN":
            if args["appid"] not in self.shortcuts:
                raise SteamError(502, f"Steam: Error: Not a non-Steam shortcut: {args['appid']}")
            if self.on_run:
                asyncio.get_running_loop().create_task(self.on_run(args["appid"]))
            return True
        if name == "_JS_TERMINATE":
            if self.stop_mode == "polite" or (self.stop_mode == "force" and args.get("force")):
                self.proc.set_running(args["appid"], False)
            return True
        if name == "_JS_REMOVE":
            self.shortcuts.pop(args["appid"], None)
            return True
        if name in ("_JS_ART", "_JS_ICON"):
            return True
        raise AssertionError(name)


class SteamBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.steam_root = self.home / ".local/share/Steam"
        (self.steam_root / "steamapps/compatdata").mkdir(parents=True)
        (self.steam_root / "userdata").mkdir(parents=True)
        self.games_dir = self.base / "games"
        self.games_dir.mkdir()
        self.fm = FileManager(
            roots=[
                FileRoot(id="home", label="Home", path=self.home),
                FileRoot(id="games", label="Games", path=self.games_dir),
            ]
        )
        self.jobs = JobManager(self.base / "state")
        self.proc = FakeProc(self.base / "proc")
        self.fake = FakeSteam(self.proc, self.steam_root)
        self.games = sg.SteamGames(
            self.fm,
            self.jobs,
            steam_root=self.steam_root,
            home=self.home,
            proc_dir=str(self.proc.dir),
            poll_interval=0.01,
            start_timeout=0.5,
        )
        self.games._js = self.fake.js  # type: ignore[method-assign]

    async def asyncTearDown(self) -> None:
        await self.jobs.shutdown(timeout=1.0)
        self._tmp.cleanup()


class TestRanker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_windows_folder_ranking(self) -> None:
        g = self.base / "Hollow Knight"
        write(g / "hollow_knight.exe", b"x" * 3_000_000)
        write(g / "UnityCrashHandler64.exe", b"x" * 1_000_000)
        write(g / "unins000.exe", b"x" * 900_000)
        write(g / "_CommonRedist/vcredist/vc_redist.x64.exe", b"x" * 20_000_000)
        write(g / "Redist/dxsetup.exe")
        write(g / "tools/setup.exe", b"x" * 5_000_000)
        write(g / "readme.txt")
        cands = sg.scan_executables(g)
        names = [c["name"] for c in cands]
        self.assertEqual(names[0], "hollow_knight.exe")
        self.assertNotIn("UnityCrashHandler64.exe", names)
        self.assertNotIn("unins000.exe", names)
        self.assertNotIn("vc_redist.x64.exe", names)
        self.assertNotIn("dxsetup.exe", names)
        setup = next(c for c in cands if c["name"] == "setup.exe")
        self.assertTrue(setup["installer"])
        self.assertEqual(cands[0]["kind"], "windows")

    def test_unreal_stub_beats_shipping_and_engine_is_skipped(self) -> None:
        g = self.base / "Stray"
        write(g / "Stray.exe", b"x" * 200_000)
        write(g / "Hk_project/Binaries/Win64/Stray-Win64-Shipping.exe", b"x" * 90_000_000)
        write(g / "Engine/Binaries/Win64/CrashReportClient.exe", b"x" * 20_000_000)
        write(g / "Engine/Extras/Redist/en-us/UEPrereqSetup_x64.exe", b"x" * 20_000_000)
        cands = sg.scan_executables(g)
        self.assertEqual(cands[0]["name"], "Stray.exe")
        self.assertEqual({c["name"] for c in cands}, {"Stray.exe", "Stray-Win64-Shipping.exe"})

    def test_linux_candidates(self) -> None:
        g = self.base / "Celeste"
        write(g / "start.sh", b"#!/bin/sh\n", 0o755)
        write(g / "Celeste.bin.x86_64", b"\x7fELF" + b"\x00" * 5000, 0o755)
        write(g / "game_binary", b"\x7fELF" + b"\x00" * 8000, 0o755)
        write(g / "not_exec", b"\x7fELF" + b"\x00" * 8000, 0o644)
        write(g / "script_helper.sh", b"#!/bin/sh\n", 0o755)
        write(g / "Celeste.AppImage", b"\x7fELF" + b"\x00" * 100, 0o644)
        cands = sg.scan_executables(g)
        names = [c["name"] for c in cands]
        self.assertIn("game_binary", names)
        self.assertNotIn("not_exec", names)
        self.assertTrue(all(c["kind"] == "linux" for c in cands))
        self.assertLess(names.index("start.sh"), names.index("script_helper.sh"))

    def test_hidden_symlinked_and_newer_than(self) -> None:
        g = self.base / "G"
        write(g / ".hidden/game.exe")
        write(g / "game.exe", b"x" * 10)
        (g / "loop").symlink_to(g)
        names = [c["name"] for c in sg.scan_executables(g)]
        self.assertEqual(names, ["game.exe"])
        self.assertEqual(sg.scan_executables(g, newer_than=time.time() + 60), [])

    def test_suggest_name_and_installer_names(self) -> None:
        exe = write(self.base / "Hades II/Ship/Win64/Hades2.exe")
        self.assertEqual(sg.suggest_name(exe), "Ship")
        exe2 = write(self.base / "Dead_Cells/bin/x64/deadcells.exe")
        self.assertEqual(sg.suggest_name(exe2), "Dead Cells")
        self.assertEqual(sg.suggest_name(self.base / "Hades II"), "Hades II")
        for n in ("setup.exe", "setup_hades_1.0_(123).exe", "Game-Installer.exe", "install.exe", "GameSetup.exe"):
            self.assertTrue(sg.is_installer_name(n), n)
        for n in ("Hades.exe", "settings.exe", "upsetting.exe"):
            self.assertFalse(sg.is_installer_name(n), n)

    def test_installer_title(self) -> None:
        self.assertEqual(sg.installer_title("setup_the_witcher_3_1.32_(12345).exe"), "The Witcher 3")
        self.assertEqual(sg.installer_title("setup_witcher.exe"), "Witcher")
        self.assertEqual(sg.installer_title("Hollow Knight Setup.exe"), "Hollow Knight")
        self.assertEqual(sg.installer_title("GameInstaller.exe"), "Game")
        self.assertEqual(sg.installer_title("setup.exe"), "")
        self.assertEqual(sg.installer_title("7z2606-x64.exe"), "7Z2606")
        self.assertEqual(sg.installer_title("game_setup_win64.exe"), "Game")
        self.assertEqual(sg.installer_title("setup_hollow_quest_v1.2_(67890).exe"), "Hollow Quest")
        self.assertEqual(sg.installer_title("setup_hollow_knight_1.5.78.11833_(64bit)_(52132).exe"), "Hollow Knight")
        self.assertEqual(sg.installer_title("setup_half-life_2.exe"), "Half-Life 2")

    def test_clean_title(self) -> None:
        table = {
            "Escape from Ever After [FitGirl Repack]": "Escape from Ever After",
            "Escape from Ever After (v2.7.4, MULTi6) [FitGirl Repack]": "Escape from Ever After",
            "Born of Bread (vRC2.44d + Windows 7 Fix, MULTi6) "
            "[FitGirl Repack, Selective Download - from 1.8 GB]": "Born of Bread",
            "Hollow Quest v1.2 (GOG)": "Hollow Quest",
            "The.Witcher.3.Wild.Hunt-GOG": "The Witcher 3 Wild Hunt",
            "Hades.II.v1.0.Build.1234-RUNE": "Hades II",
            "Some Game (EN, DE, FR)": "Some Game",
            "Stalker 2 Heart of Chornobyl-TENOKE": "Stalker 2 Heart of Chornobyl",
        }
        for name in ("Half-Life 2", "Doom 64", "1000xRESIST", "F-ZERO", "PAC-MAN", "X-COM", "CYBERPUNK-2077",
                     "Game (2019)", "Grand Theft Auto V"):
            table[name] = name
        for raw, want in table.items():
            self.assertEqual(sg.clean_title(raw), want, raw)
        self.assertEqual(sg.clean_title("[FitGirl Repack]"), "[FitGirl Repack]")  # nothing left: old name
        folder = self.base / "Escape from Ever After [FitGirl Repack]"
        folder.mkdir()
        self.assertEqual(sg.suggest_name(folder), "Escape from Ever After")
        self.assertEqual(sg.suggest_name(write(self.base / "Hollow Quest v1.2 (GOG)/bin/game.exe")), "Hollow Quest")

    def test_app_running(self) -> None:
        proc = FakeProc(self.base / "proc")
        self.assertFalse(sg.app_running(42, str(proc.dir)))
        proc.set_running(42, True)
        self.assertTrue(sg.app_running(42, str(proc.dir)))
        self.assertFalse(sg.app_running(4, str(proc.dir)))  # AppId=4 must not match AppId=42
        proc.set_running(42, False)
        self.assertFalse(sg.app_running(42, str(proc.dir)))


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestSteamScriptsParse(unittest.TestCase):
    def test_every_snippet_is_valid_javascript(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for body, name in JS_NAMES.items():
                expr = "(async () => {" + sg._PRELUDE.replace("__ARGS__", json.dumps({"x": '"; alert(1); "'})) + body + "})()"
                path = Path(tmp) / f"{name}.js"
                path.write_text(expr, encoding="utf-8")
                res = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, f"{name}: {res.stderr}")


class TestShortcuts(SteamBase):
    async def test_compat_tools_filtered(self) -> None:
        res = await self.games.compat_tools()
        names = [t["name"] for t in res["tools"]]
        self.assertEqual(res["default"], "proton_11")
        self.assertNotIn("steamlinuxruntime", names)
        self.assertNotIn("steamlinuxruntime_sniper", names)
        self.assertTrue(next(t for t in res["tools"] if t["name"] == "proton_5")["is_legacy"])

    async def test_add_windows_uses_default_proton_and_never_ld_preload(self) -> None:
        write(self.games_dir / "Hades/Hades.exe", b"x" * 1000)
        info = await self.games.add_shortcut("games", "Hades/Hades.exe", "Hades", clear_ld_preload=True)
        name, args = self.fake.calls[-1]
        self.assertEqual(name, "_JS_ADD")
        self.assertEqual(args["compat_tool"], "proton_11")
        self.assertEqual(args["launch_options"], "")
        self.assertEqual(args["exe"], str(self.games_dir / "Hades/Hades.exe"))
        self.assertEqual(args["start_dir"], str(self.games_dir / "Hades"))
        self.assertEqual(info["exe"], str(self.games_dir / "Hades/Hades.exe"))
        self.assertEqual(info["kind"], "windows")
        await self.games.add_shortcut("games", "Hades/Hades.exe", "Hades GE", "GE-Proton11-16-x86_64")
        self.assertEqual(self.fake.calls[-1][1]["compat_tool"], "GE-Proton11-16-x86_64")

    async def test_add_linux_chmod_move_and_ld_preload(self) -> None:
        app = write(self.games_dir / "dl/Ryujinx.AppImage", b"\x7fELF" + b"\x00" * 100, 0o644)
        info = await self.games.add_shortcut(
            "games", "dl/Ryujinx.AppImage", "Ryujinx", "proton_11", move_appimage=True, clear_ld_preload=True
        )
        moved = self.home / "AppImages/Ryujinx.AppImage"
        self.assertFalse(app.exists())
        self.assertTrue(moved.exists())
        self.assertTrue(os.access(moved, os.X_OK))
        _, args = self.fake.calls[-1]
        self.assertEqual(args["compat_tool"], "")  # native: no tool at all
        self.assertEqual(args["launch_options"], 'LD_PRELOAD="" %command%')
        self.assertEqual(args["exe"], str(moved))
        self.assertEqual(info["kind"], "linux")
        # A second AppImage with the same name is renamed, not overwritten.
        write(self.games_dir / "dl/Ryujinx.AppImage", b"\x7fELF" + b"\x00" * 100, 0o755)
        await self.games.add_shortcut("games", "dl/Ryujinx.AppImage", "R2", move_appimage=True)
        self.assertTrue((self.home / "AppImages/Ryujinx (2).AppImage").exists())

    async def test_add_rejects_non_games_and_bad_names(self) -> None:
        write(self.games_dir / "notes.txt")
        write(self.games_dir / "g.exe")
        with self.assertRaises(FileError) as ctx:
            await self.games.add_shortcut("games", "notes.txt", "Notes")
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(FileError):
            await self.games.add_shortcut("games", "g.exe", "  \x00 ")
        with self.assertRaises(FileError) as ctx:
            await self.games.add_shortcut("games", "../../etc/passwd", "x")
        self.assertEqual(ctx.exception.status, 403)

    async def test_list_and_get_with_prefix(self) -> None:
        self.fake.add_existing(111, "Wolverine", "/g/W.exe", "proton_11")
        self.fake.add_existing(222, "Celeste", "/g/celeste")
        (self.steam_root / "steamapps/compatdata/111/pfx/drive_c").mkdir(parents=True)
        items = await self.games.list_shortcuts()
        by = {i["appid"]: i for i in items}
        self.assertTrue(by[111]["has_prefix"])
        self.assertEqual(by[111]["prefix"], {"root": "home", "path": ".local/share/Steam/steamapps/compatdata/111/pfx/drive_c"})
        self.assertFalse(by[222]["has_prefix"])
        one = await self.games.shortcut(111)
        self.assertEqual(one["exe"], "/g/W.exe")
        with self.assertRaises(FileError):
            await self.games.shortcut("abc")

    async def test_scan_file_and_folder(self) -> None:
        write(self.games_dir / "Celeste/Celeste.exe", b"x" * 100)
        res = self.games.scan("games", "Celeste")
        self.assertEqual(res["name"], "Celeste")
        self.assertEqual(res["candidates"][0]["loc"], {"root": "games", "path": "Celeste/Celeste.exe"})
        res = self.games.scan("games", "Celeste/Celeste.exe")
        self.assertFalse(res["folder"])
        write(self.games_dir / "Setups/setup_hades_ii_1.0_(777).exe")
        res = self.games.scan("games", "Setups/setup_hades_ii_1.0_(777).exe")
        self.assertEqual(res["name"], "Hades Ii")
        self.assertTrue(res["candidates"][0]["installer"])
        # A lone .exe at the top of a root, or in Downloads, is named after itself.
        write(self.games_dir / "7z2606-x64.exe")
        self.assertEqual(self.games.scan("games", "7z2606-x64.exe")["name"], "7Z2606")
        write(self.games_dir / "Downloads/Celeste_v1.4.exe")
        self.assertEqual(self.games.scan("games", "Downloads/Celeste_v1.4.exe")["name"], "Celeste")
        write(self.games_dir / "readme.txt")
        with self.assertRaises(FileError):
            self.games.scan("games", "readme.txt")

    async def test_artwork_types_and_icon_file(self) -> None:
        self.fake.add_existing(111, "W", "/g/W.exe", "proton_11")
        await self.games.set_artwork(111, "capsule", PNG, "png")
        await self.games.set_artwork(111, "wide", PNG, "jpg")
        arts = [a for n, a in self.fake.calls if n == "_JS_ART"]
        self.assertEqual([a["type"] for a in arts], [0, 3])
        self.assertEqual(base64.b64decode(arts[0]["data"]), PNG)
        await self.games.set_artwork(111, "icon", PNG, "png")
        icon = self.steam_root / "userdata/4242/config/grid/111_icon.png"
        self.assertEqual(icon.read_bytes(), PNG)
        self.assertEqual(self.fake.calls[-1], ("_JS_ICON", {"appid": 111, "path": str(icon)}))
        with self.assertRaises(FileError):
            await self.games.set_artwork(111, "banner", PNG, "png")
        with self.assertRaises(FileError):
            await self.games.set_artwork(111, "hero", PNG, "webp")


class TestInstaller(SteamBase):
    def _installer_creates_prefix(self, exit_after: float = 0.05) -> None:
        async def on_run(appid: int) -> None:
            await asyncio.sleep(0.02)
            self.proc.set_running(appid, True)
            drive_c = self.steam_root / f"steamapps/compatdata/{appid}/pfx/drive_c"
            write(drive_c / "Program Files/My Game/MyGame.exe", b"x" * 2_000_000)
            write(drive_c / "Program Files/My Game/unins000.exe", b"x" * 900_000)
            write(drive_c / "Program Files/My Game/Launcher.exe", b"x" * 300_000)
            write(drive_c / "windows/system32/notepad.exe", b"x" * 100_000)
            write(drive_c / "Program Files (x86)/Internet Explorer/iexplore.exe", b"x" * 100_000)
            write(drive_c / "users/steamuser/AppData/Local/Temp/is-123/setup.tmp.exe", b"x" * 100_000)
            await asyncio.sleep(exit_after)
            self.proc.set_running(appid, False)

        self.fake.on_run = on_run

    async def test_full_install_and_repoint_keeps_appid_and_tool(self) -> None:
        write(self.games_dir / "dl/setup_my_game.exe", b"x" * 5000)
        self._installer_creates_prefix()
        job = await self.games.start_install("games", "dl/setup_my_game.exe", "My Game", "GE-Proton11-16-x86_64")
        self.assertEqual(job["target"], "dl")
        await self.jobs.wait(job["id"])
        done = self.jobs.get(job["id"])
        self.assertEqual(done["status"], "done", done)
        appid = done["meta"]["appid"]
        self.assertEqual(done["meta"]["stage"], "pick_exe")
        self.assertEqual(self.fake.shortcuts[appid]["compat_tool"], "GE-Proton11-16-x86_64")

        res = await self.games.install_scan(job["id"])
        names = [c["name"] for c in res["candidates"]]
        self.assertEqual(names[0], "MyGame.exe")
        self.assertNotIn("notepad.exe", names)
        self.assertNotIn("iexplore.exe", names)
        self.assertNotIn("unins000.exe", names)
        self.assertNotIn("setup.tmp.exe", names)
        self.assertEqual(res["prefix"]["root"], "home")

        n_before = len(self.fake.calls)
        out = await self.games.install_finish(job["id"], path=res["candidates"][0]["path"])
        after = self.fake.names()[n_before:]
        self.assertEqual(after, ["_JS_REPOINT"])  # no new shortcut, no tool change
        rp = self.fake.calls[-1][1]
        self.assertEqual(rp["appid"], appid)
        self.assertTrue(rp["exe"].endswith("My Game/MyGame.exe"))
        self.assertTrue(rp["start_dir"].endswith("My Game/"))
        self.assertEqual(out["job"]["meta"]["stage"], "finished")
        self.assertEqual(self.fake.shortcuts[appid]["compat_tool"], "GE-Proton11-16-x86_64")
        with self.assertRaises(FileError) as ctx:
            await self.games.install_finish(job["id"], path=res["candidates"][0]["path"])
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(FileError):
            await self.games.install_abort(job["id"])

    async def test_pick_outside_prefix_and_roots_is_refused(self) -> None:
        write(self.games_dir / "dl/setup.exe")
        self._installer_creates_prefix()
        job = await self.games.start_install("games", "dl/setup.exe", "G")
        await self.jobs.wait(job["id"])
        outside = write(self.base / "elsewhere/evil.exe")
        with self.assertRaises(FileError) as ctx:
            await self.games.install_finish(job["id"], path=str(outside))
        self.assertEqual(ctx.exception.status, 403)
        # A Files root is fine (games installed to Z:\...): scan it with all files.
        write(self.games_dir / "Installed/Game/game.exe", b"x" * 100)
        res = await self.games.install_scan(job["id"], "games", "Installed", all_files=True)
        self.assertEqual(res["candidates"][0]["name"], "game.exe")
        out = await self.games.install_finish(job["id"], "games", "Installed/Game/game.exe")
        self.assertEqual(out["job"]["meta"]["stage"], "finished")

    async def test_never_started_then_abort_deletes_prefix(self) -> None:
        write(self.games_dir / "dl/setup.exe")
        job = await self.games.start_install("games", "dl/setup.exe", "G")
        await self.jobs.wait(job["id"])
        failed = self.jobs.get(job["id"])
        self.assertEqual(failed["status"], "error")
        self.assertIn("did not start", failed["error"])
        appid = failed["meta"]["appid"]
        compat = self.steam_root / f"steamapps/compatdata/{appid}"
        write(compat / "pfx/drive_c/x.txt")
        out = await self.games.install_abort(job["id"], delete_prefix=True)
        self.assertTrue(out["prefix_deleted"])
        self.assertFalse(compat.exists())
        self.assertNotIn(appid, self.fake.shortcuts)
        self.assertEqual(out["job"]["meta"]["stage"], "aborted")

    async def test_cancel_asks_steam_to_stop(self) -> None:
        write(self.games_dir / "dl/setup.exe")
        self._installer_creates_prefix(exit_after=30)
        job = await self.games.start_install("games", "dl/setup.exe", "G")
        for _ in range(100):
            if (self.jobs.get(job["id"]) or {}).get("detail", "").endswith("console"):
                break
            await asyncio.sleep(0.01)
        self.assertTrue(self.jobs.cancel(job["id"]))
        await self.jobs.wait(job["id"])
        self.assertEqual(self.jobs.get(job["id"])["status"], "cancelled")
        self.assertIn("_JS_TERMINATE", self.fake.names())
        # Finish and Abort still work on a cancelled install.
        await self.games.install_abort(job["id"])

    async def test_installer_refused_while_a_game_runs(self) -> None:
        write(self.games_dir / "dl/setup.exe")
        self.proc.set_running(999, True)
        with self.assertRaises(FileError) as ctx:
            await self.games.start_install("games", "dl/setup.exe", "G")
        self.assertEqual(ctx.exception.status, 409)
        self.assertNotIn("_JS_ADD", self.fake.names())


class TestInstallerLifecycle(SteamBase):
    """Review findings 2026-12-03: restarts, Cancel, races, settled status."""

    def _pending(self, appid: int, status: str = "interrupted", stage: str = "installing") -> dict[str, Any]:
        self.fake.add_existing(appid, "Setup", str(self.games_dir / "setup.exe"), "proton_11")
        job = self.jobs.create(
            "steam_install",
            "Install G",
            meta={"appid": appid, "stage": stage, "t0": time.time() - 5, "name": "G", "keep": "Finish or abort this install first"},
        )
        self.jobs.update(job["id"], status=status, error="PocketScope stopped while this job was running")
        return job

    async def test_restart_mid_install_never_touches_a_running_installer(self) -> None:
        job = self._pending(777)
        compat = write(self.steam_root / "steamapps/compatdata/777/pfx/drive_c/Game/game.exe").parents[2]
        self.proc.set_running(777, True)
        for call in (
            self.games.install_abort(job["id"], delete_prefix=True),
            self.games.install_finish(job["id"], path=str(compat / "drive_c/Game/game.exe")),
        ):
            with self.assertRaises(FileError) as ctx:
                await call
            self.assertEqual(ctx.exception.status, 409)
        self.assertTrue(compat.exists())
        self.assertIn(777, self.fake.shortcuts)
        self.proc.set_running(777, False)
        out = await self.games.install_abort(job["id"], delete_prefix=True)
        self.assertTrue(out["prefix_deleted"])
        settled = self.jobs.get(job["id"])
        self.assertEqual((settled["status"], settled["error"]), ("cancelled", ""))
        self.assertFalse(settled["meta"]["keep"])

    async def test_finish_after_error_settles_the_job(self) -> None:
        job = self._pending(778, status="error")
        exe = write(self.steam_root / "steamapps/compatdata/778/pfx/drive_c/Game/game.exe")
        out = await self.games.install_finish(job["id"], path=str(exe))
        self.assertEqual((out["job"]["status"], out["job"]["error"]), ("done", ""))
        self.assertEqual(out["job"]["detail"], "Ready to play: game.exe")

    async def test_pending_install_is_never_removed_or_pruned(self) -> None:
        job = self._pending(779, status="error")
        with self.assertRaises(ValueError):
            self.jobs.remove(job["id"])
        for i in range(40):
            j = self.jobs.create("extract", f"x{i}")
            self.jobs.update(j["id"], status="done")
        self.jobs._prune()
        self.assertIsNotNone(self.jobs.get(job["id"]))

    async def test_cancel_while_steam_is_still_starting_it(self) -> None:
        write(self.games_dir / "dl/setup.exe")

        async def late_start(appid: int) -> None:
            await asyncio.sleep(0.15)
            self.proc.set_running(appid, True)
            await asyncio.sleep(30)

        self.fake.on_run = late_start
        job = await self.games.start_install("games", "dl/setup.exe", "G")
        while "_JS_RUN" not in self.fake.names():
            await asyncio.sleep(0.005)
        self.jobs.cancel(job["id"])
        await self.jobs.wait(job["id"])
        appid = self.jobs.get(job["id"])["meta"]["appid"]
        self.assertGreaterEqual(self.fake.names().count("_JS_TERMINATE"), 2)  # at Cancel and when it showed up
        self.assertFalse(sg.app_running(appid, str(self.proc.dir)))
        self.assertEqual(self.jobs.get(job["id"])["status"], "cancelled")
        self.assertEqual(self.jobs.get(job["id"])["meta"]["stage"], "pick_exe")

    async def test_installer_that_ignores_stop_gets_force_then_is_left(self) -> None:
        write(self.games_dir / "dl/setup.exe")
        self.games.stop_grace = 0.05
        self.fake.stop_mode = "never"

        async def stubborn(appid: int) -> None:
            self.proc.set_running(appid, True)
            await asyncio.sleep(30)

        self.fake.on_run = stubborn
        job = await self.games.start_install("games", "dl/setup.exe", "G")
        for _ in range(200):
            if (self.jobs.get(job["id"]) or {}).get("detail", "").endswith("console"):
                break
            await asyncio.sleep(0.01)
        self.jobs.cancel(job["id"])
        await asyncio.wait_for(self.jobs.wait(job["id"]), 3)
        stops = [a.get("force") for n, a in self.fake.calls if n == "_JS_TERMINATE"]
        self.assertEqual(stops, [False, True])
        self.assertEqual(self.jobs.get(job["id"])["status"], "cancelled")
        with self.assertRaises(FileError) as ctx:  # still running: Abort waits
            await self.games.install_abort(job["id"], delete_prefix=True)
        self.assertEqual(ctx.exception.status, 409)

    async def test_double_start_and_finish_abort_race(self) -> None:
        write(self.games_dir / "dl/setup.exe")

        async def runs(appid: int) -> None:
            self.proc.set_running(appid, True)
            await asyncio.sleep(0.1)
            self.proc.set_running(appid, False)

        self.fake.on_run = runs
        first, second = await asyncio.gather(
            self.games.start_install("games", "dl/setup.exe", "G"),
            self.games.start_install("games", "dl/setup.exe", "G"),
            return_exceptions=True,
        )
        results = [first, second]
        self.assertEqual(sum(isinstance(r, FileError) and r.status == 409 for r in results), 1, results)
        self.assertEqual(self.fake.names().count("_JS_ADD"), 1)
        job = next(r for r in results if isinstance(r, dict))
        await self.jobs.wait(job["id"])
        appid = self.jobs.get(job["id"])["meta"]["appid"]
        exe = write(self.steam_root / f"steamapps/compatdata/{appid}/pfx/drive_c/G/g.exe")
        fin, ab = await asyncio.gather(
            self.games.install_finish(job["id"], path=str(exe)),
            self.games.install_abort(job["id"], delete_prefix=True),
            return_exceptions=True,
        )
        self.assertEqual(sum(isinstance(r, FileError) and r.status == 409 for r in (fin, ab)), 1, (fin, ab))
        self.assertEqual(exe.exists(), isinstance(ab, FileError))

    async def test_proton_choice_is_validated_and_default_fallback(self) -> None:
        write(self.games_dir / "dl/setup.exe")
        write(self.games_dir / "G/game.exe")
        for bad in ("Loading…", "Steam: Error: compat tool list unavailable"):
            with self.assertRaises(FileError) as ctx:
                await self.games.start_install("games", "dl/setup.exe", "G", bad)
            self.assertEqual(ctx.exception.status, 400)
            with self.assertRaises(FileError):
                await self.games.add_shortcut("games", "G/game.exe", "G", bad)
        self.assertNotIn("_JS_ADD", self.fake.names())
        self.fake.tools_fail = True
        self.games._tools_cache = None
        info = await self.games.add_shortcut("games", "G/game.exe", "G")
        add = next(a for n, a in self.fake.calls if n == "_JS_ADD")
        self.assertEqual((add["compat_tool"], add["default_tool"]), ("", True))
        self.assertEqual(info["compat_tool"], "proton_11")
        with self.assertRaises(SteamError):  # a named tool can't be checked: refuse
            await self.games.add_shortcut("games", "G/game.exe", "G", "proton_11")

    async def test_finish_and_scan_input_checks(self) -> None:
        job = self._pending(780, status="done", stage="pick_exe")
        drive_c = self.steam_root / "steamapps/compatdata/780/pfx/drive_c"
        outside = write(self.base / "elsewhere/evil.exe")
        drive_c.mkdir(parents=True)
        (drive_c / "link.exe").symlink_to(outside)
        for path, code in (("a\x00b.exe", 400), ("relative/game.exe", 400), ("", 400), (str(drive_c / "link.exe"), 403)):
            with self.assertRaises(FileError) as ctx:
                await self.games.install_finish(job["id"], path=path)
            self.assertEqual(ctx.exception.status, code, path)
        with self.assertRaises(FileError) as ctx:
            await self.games.install_scan(job["id"], "", "Installed")
        self.assertEqual(ctx.exception.status, 400)
        # Many Linux files beside the game's .exe don't push it past the limit.
        for i in range(40):
            write(self.games_dir / f"Big/tools/run{i:02}.sh", b"#!/bin/sh\n", mode=0o755)
        write(self.games_dir / "Big/zz/Game.exe", b"x" * 1000)
        res = await self.games.install_scan(job["id"], "games", "Big", all_files=True)
        self.assertEqual([c["name"] for c in res["candidates"]], ["Game.exe"])


class TestAppImageAndArtworkChecks(SteamBase):
    async def test_appimage_move_skips_broken_symlink_and_moves_back_on_steam_error(self) -> None:
        src = write(self.games_dir / "Game.AppImage", b"\x7fELF" + b"x" * 5000, mode=0o755)
        appimages = self.home / "AppImages"
        appimages.mkdir(parents=True)
        (appimages / "Game.AppImage").symlink_to(self.base / "gone")
        self.fake.add_fails = True
        with self.assertRaises(SteamError):
            await self.games.add_shortcut("games", "Game.AppImage", "Game", move_appimage=True)
        self.assertTrue(src.exists())  # put back: no shortcut was made
        self.fake.add_fails = False
        info = await self.games.add_shortcut("games", "Game.AppImage", "Game", move_appimage=True)
        self.assertEqual(Path(info["exe"]).name, "Game (2).AppImage")
        self.assertTrue((appimages / "Game.AppImage").is_symlink())

    async def test_appimage_already_in_symlinked_folder_is_not_renamed(self) -> None:
        real = self.games_dir / "MyAppImages"
        write(real / "Tool.AppImage", b"\x7fELF" + b"x" * 5000, mode=0o755)
        (self.home).mkdir(parents=True, exist_ok=True)
        (self.home / "AppImages").symlink_to(real)
        info = await self.games.add_shortcut("games", "MyAppImages/Tool.AppImage", "Tool", move_appimage=True)
        self.assertEqual(Path(info["exe"]).name, "Tool.AppImage")
        self.assertEqual(sorted(p.name for p in real.iterdir()), ["Tool.AppImage"])

    async def test_icon_for_a_non_shortcut_writes_nothing(self) -> None:
        with self.assertRaises(FileError) as ctx:
            await self.games.set_artwork(570, "icon", PNG, "png")
        self.assertEqual(ctx.exception.status, 404)
        self.assertFalse((self.steam_root / "userdata/4242/config/grid").exists())


class TestRunInPrefix(SteamBase):
    async def test_temp_shortcut_shares_the_game_prefix(self) -> None:
        self.fake.add_existing(111, "Wolverine", "/g/W.exe", "GE-Proton11-5-x86_64")
        compat = self.steam_root / "steamapps/compatdata/111"
        (compat / "pfx").mkdir(parents=True)
        write(self.games_dir / "patches/patch.exe")

        async def on_run(appid: int) -> None:
            self.proc.set_running(appid, True)
            (self.steam_root / f"steamapps/compatdata/{appid}").mkdir()
            await asyncio.sleep(0.03)
            self.proc.set_running(appid, False)

        self.fake.on_run = on_run
        job = await self.games.run_in_prefix(111, "games", "patches/patch.exe")
        await self.jobs.wait(job["id"])
        done = self.jobs.get(job["id"])
        self.assertEqual(done["status"], "done", done)
        add = next(a for n, a in self.fake.calls if n == "_JS_ADD")
        self.assertEqual(add["compat_tool"], "GE-Proton11-5-x86_64")
        self.assertEqual(add["launch_options"], f"STEAM_COMPAT_DATA_PATH={shlex.quote(str(compat))} %command%")
        tmp_id = done["meta"]["temp_appid"]
        self.assertNotIn(tmp_id, self.fake.shortcuts)
        self.assertTrue(done["meta"]["temp_removed"])
        self.assertFalse((self.steam_root / f"steamapps/compatdata/{tmp_id}").exists())
        self.assertTrue((compat / "pfx").exists())
        self.assertNotIn("_JS_REPOINT", self.fake.names())

    async def test_refusals(self) -> None:
        self.fake.add_existing(111, "W", "/g/W.exe", "proton_11")
        self.fake.add_existing(222, "Native", "/g/n")
        write(self.games_dir / "p.exe")
        with self.assertRaises(FileError) as ctx:
            await self.games.run_in_prefix(111, "games", "p.exe")
        self.assertEqual(ctx.exception.status, 404)  # no prefix yet
        with self.assertRaises(FileError) as ctx:
            await self.games.run_in_prefix(222, "games", "p.exe")
        self.assertEqual(ctx.exception.status, 400)  # not Proton
        (self.steam_root / "steamapps/compatdata/111/pfx").mkdir(parents=True)
        self.proc.set_running(111, True)
        with self.assertRaises(FileError) as ctx:
            await self.games.run_in_prefix(111, "games", "p.exe")
        self.assertEqual(ctx.exception.status, 409)

    async def test_cleanup_waits_while_the_temp_shortcut_runs(self) -> None:
        self.fake.add_existing(556, "PocketScope: patch.exe", "/g/patch.exe", "proton_11")
        game_prefix = write(self.steam_root / "steamapps/compatdata/1/pfx/x")
        job = self.jobs.create("steam_prefix_run", "Run", meta={"appid": 1, "temp_appid": 556, "temp_removed": False, "keep": "k"})
        self.jobs.update(job["id"], status="interrupted")
        self.proc.set_running(556, True)
        self.assertEqual(await self.games.cleanup_pending(), 1)
        self.assertIn(556, self.fake.shortcuts)
        self.proc.set_running(556, False)
        self.assertEqual(await self.games.cleanup_pending(), 0)
        self.assertNotIn(556, self.fake.shortcuts)
        self.assertFalse(self.jobs.get(job["id"])["meta"]["keep"])
        # The game's own shortcut and prefix are never taken for a temporary one.
        bad = self.jobs.create("steam_prefix_run", "Run", meta={"appid": 1, "temp_appid": 1, "temp_removed": False})
        self.jobs.update(bad["id"], status="error")
        self.fake.add_existing(1, "Game", "/g/G.exe", "proton_11")
        await self.games.cleanup_pending()
        self.assertIn(1, self.fake.shortcuts)
        self.assertTrue(game_prefix.exists())

    async def test_double_tap_starts_one_run(self) -> None:
        self.fake.add_existing(111, "W", "/g/W.exe", "proton_11")
        (self.steam_root / "steamapps/compatdata/111/pfx").mkdir(parents=True)
        write(self.games_dir / "p.exe")

        async def runs(appid: int) -> None:
            self.proc.set_running(appid, True)
            await asyncio.sleep(0.05)
            self.proc.set_running(appid, False)

        self.fake.on_run = runs
        res = await asyncio.gather(
            self.games.run_in_prefix(111, "games", "p.exe"),
            self.games.run_in_prefix(111, "games", "p.exe"),
            return_exceptions=True,
        )
        self.assertEqual(sum(isinstance(r, FileError) and r.status == 409 for r in res), 1, res)
        self.assertEqual(self.fake.names().count("_JS_ADD"), 1)
        job = next(r for r in res if isinstance(r, dict))
        await self.jobs.wait(job["id"])

    async def test_cleanup_pending_removes_leftover_temp_shortcut(self) -> None:
        self.fake.add_existing(555, "PocketScope: patch.exe", "/g/patch.exe", "proton_11")
        job = self.jobs.create("steam_prefix_run", "Run", meta={"appid": 1, "temp_appid": 555, "temp_removed": False})
        self.jobs.update(job["id"], status="interrupted")
        await self.games.cleanup_pending()
        self.assertNotIn(555, self.fake.shortcuts)
        self.assertTrue(self.jobs.get(job["id"])["meta"]["temp_removed"])


class FakeSgdb:
    def __init__(self) -> None:
        self.auth: list[str] = []
        self.params: list[dict[str, str]] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/api/v2/search/autocomplete/{term}", self.search)
        app.router.add_get("/api/v2/{endpoint}/game/{gid}", self.assets)
        app.router.add_get("/img/{name}", self.image)
        return app

    async def search(self, request: web.Request) -> web.Response:
        self.auth.append(request.headers.get("Authorization", ""))
        if request.headers.get("Authorization") != "Bearer " + "k" * 32:
            return web.json_response({"success": False}, status=401)
        return web.json_response(
            {"success": True, "data": [{"id": 7, "name": request.match_info["term"], "release_date": 1500000000, "verified": True}]}
        )

    async def assets(self, request: web.Request) -> web.Response:
        self.params.append(dict(request.query))
        base = f"http://{request.host}/img"
        return web.json_response(
            {
                "success": True,
                "data": [
                    {"id": 1, "url": f"{base}/a.png", "thumb": f"{base}/a_t.png", "width": 600, "height": 900},
                    {"id": 2, "url": "https://evil.example/b.png", "thumb": "https://evil.example/b.png"},
                ],
            }
        )

    async def image(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        if name == "page.png":
            return web.Response(body=b"<html>", content_type="text/html")
        return web.Response(body=PNG + (b"\x00" * 4096 if name == "big.png" else b""), content_type="image/png")


class TestSteamGridDB(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.fake = FakeSgdb()
        self.srv = TestServer(self.fake.app())
        await self.srv.start_server()
        self.base = str(self.srv.make_url("")).rstrip("/")
        self.key = "k" * 32

    async def asyncTearDown(self) -> None:
        await self.srv.close()

    def client(self, key: str | None = None) -> SteamGridDB:
        return SteamGridDB(
            lambda: self.key if key is None else key,
            api_base=self.base + "/api/v2",
            image_check=lambda u: u.startswith(self.base + "/img/"),
            ssl=False,
        )

    async def test_search_assets_and_fetch(self) -> None:
        c = self.client()
        games = await c.search("Hollow Knight")
        self.assertEqual(games, [{"id": 7, "name": "Hollow Knight", "year": 2017, "verified": True}])
        self.assertEqual(self.fake.auth[-1], "Bearer " + self.key)
        assets = await c.assets(7, "capsule")
        self.assertEqual([a["id"] for a in assets], [1])  # foreign host dropped
        self.assertIn("600x900", self.fake.params[-1]["dimensions"])
        self.assertEqual(self.fake.params[-1]["types"], "static")
        self.assertEqual(self.fake.params[-1]["nsfw"], "false")
        data, ext = await c.fetch_image(assets[0]["url"])
        self.assertEqual((data[:8], ext), (PNG[:8], "png"))

    async def test_errors(self) -> None:
        with self.assertRaises(FileError) as ctx:
            await self.client(key="").search("x")
        self.assertIn("API key", ctx.exception.message)
        with self.assertRaises(FileError) as ctx:
            await self.client(key="w" * 32).search("x")
        self.assertIn("rejected", ctx.exception.message)
        c = self.client()
        with self.assertRaises(FileError):
            await c.assets(7, "banner")
        with self.assertRaises(FileError) as ctx:
            await c.fetch_image("https://evil.example/x.png")
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(FileError) as ctx:
            await c.fetch_image(self.base + "/img/page.png")
        self.assertEqual(ctx.exception.status, 415)
        old = sgdb_mod.MAX_IMAGE_BYTES
        sgdb_mod.MAX_IMAGE_BYTES = 1024
        try:
            with self.assertRaises(FileError) as ctx:
                await c.fetch_image(self.base + "/img/big.png")
            self.assertEqual(ctx.exception.status, 413)
        finally:
            sgdb_mod.MAX_IMAGE_BYTES = old

    def test_image_host_allowlist(self) -> None:
        self.assertTrue(allowed_image_url("https://cdn2.steamgriddb.com/grid/abc.png"))
        for bad in (
            "http://cdn2.steamgriddb.com/a.png",
            "https://evil.example/a.png",
            "https://steamgriddb.com.evil.example/a.png",
            "https://user@cdn2.steamgriddb.com/a.png",
            "https://cdn2.steamgriddb.com:8443/a.png",
            "file:///etc/passwd",
        ):
            self.assertFalse(allowed_image_url(bad), bad)


class FakeArtSource:
    """SteamGridDB stand-in for the artwork route: the hero image fails."""

    enabled = True

    def __init__(self) -> None:
        self.fetched: list[str] = []

    async def assets(self, game_id: Any, kind: str) -> list[dict[str, Any]]:
        return [] if kind == "icon" else [{"url": f"https://cdn2.steamgriddb.com/{kind}.png"}]

    async def fetch_image(self, url: str) -> tuple[bytes, str]:
        self.fetched.append(url)
        if "hero" in url:
            raise FileError(413, "Image is too large")
        return PNG, "png"


class TestSteamCef(unittest.IsolatedAsyncioTestCase):
    """The CDP client itself, against a fake DevTools endpoint."""

    async def asyncSetUp(self) -> None:
        self.reply: dict[str, Any] = {}
        app = web.Application()
        app.router.add_get("/json", self.listing)
        app.router.add_get("/devtools/page/1", self.ws)
        self.srv = TestServer(app)
        await self.srv.start_server()
        self.url = str(self.srv.make_url("")).rstrip("/")
        self.expressions: list[str] = []

    async def asyncTearDown(self) -> None:
        await self.srv.close()

    async def listing(self, request: web.Request) -> web.Response:
        ws = f"ws://{request.host}/devtools/page/1"
        return web.json_response([{"title": "SharedJSContext", "webSocketDebuggerUrl": ws}, {"title": "Other"}])

    async def ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        msg = json.loads((await ws.receive()).data)
        self.expressions.append(msg["params"]["expression"])
        await ws.send_json({"method": "Runtime.consoleAPICalled", "params": {}})  # unrelated event first
        await ws.send_json({"id": msg["id"] + 1000, "result": {}})  # someone else's answer
        await ws.send_json({"id": msg["id"], **self.reply})
        await ws.close()
        return ws

    async def test_value_exception_and_missing_tab(self) -> None:
        from pocketscope.steam_cef import SteamCef

        cef = SteamCef(self.url)
        self.reply = {"result": {"result": {"type": "number", "value": 42}}}
        self.assertEqual(await cef.evaluate("6*7"), 42)
        self.reply = {"result": {"exceptionDetails": {"exception": {"description": "Error: Not a non-Steam shortcut: 5\n  at x"}}}}
        with self.assertRaises(SteamError) as ctx:
            await cef.evaluate("boom()")
        self.assertEqual((ctx.exception.status, ctx.exception.message), (502, "Steam: Error: Not a non-Steam shortcut: 5"))
        with self.assertRaises(SteamError) as ctx:
            await cef.evaluate("1", tabs=("Steam Big Picture Mode",))
        self.assertEqual(ctx.exception.status, 503)
        with self.assertRaises(SteamError) as ctx:
            await SteamCef("http://127.0.0.1:9").evaluate("1")
        self.assertEqual(ctx.exception.status, 503)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    async def test_args_reach_javascript_unchanged(self) -> None:
        """``__ARGS__`` is a JSON literal: hostile strings stay data."""

        class Capture:
            expr = ""

            async def evaluate(self, expression: str, **_: Any) -> Any:
                Capture.expr = expression

        games = sg.SteamGames(FileManager(roots=[]), JobManager(Path(tempfile.mkdtemp())), cef=Capture())  # type: ignore[arg-type]
        args = {
            "name": "x'); A.RemoveShortcut(1); ('\"`${1}`</script>\u2028\\",
            "exe": "/home/u/Gämes/Ünïcode 🎮/game.exe",
            "n": 3,
        }
        await games._js("return ARGS;", **args)
        script = "globalThis.SteamClient = {Apps: {}}; globalThis.appStore = {};\n(" + Capture.expr + ").then((v) => process.stdout.write(JSON.stringify(v)));"
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), args)


class TestSteamRoutesAndKey(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        (self.base / "root").mkdir()
        self.settings = SettingsStore(self.base / "settings")
        fm = FileManager(settings=self.settings, roots=[FileRoot(id="t", label="T", path=self.base / "root")])
        self.server = PocketScopeServer(self.settings, ROOT / "defaults" / "pwa", file_manager=fm)
        self.fake = FakeSteam(FakeProc(self.base / "proc"), self.base)
        self.server.steam._js = self.fake.js  # type: ignore[method-assign]
        self.client = TestClient(TestServer(self.server.build_app()))
        await self.client.start_server()
        r = await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)
        self.assertEqual(r.status, 302)

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        await self.client.close()
        self._tmp.cleanup()

    async def test_key_is_write_only(self) -> None:
        key = "AbC123" * 5
        r = await self.client.post("/api/settings", json={"steamgriddb_api_key": key})
        self.assertEqual(r.status, 200)
        text = await r.text()
        self.assertNotIn(key, text)
        self.assertTrue(json.loads(text)["settings"]["steamgriddb_api_key_set"])
        self.assertEqual(self.settings.steamgriddb_api_key, key)
        r = await self.client.get("/api/settings")
        self.assertNotIn(key, await r.text())
        r = await self.client.post("/api/settings", json={"steamgriddb_api_key": "not a key!"})
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/settings", json={"steamgriddb_api_key": ""})
        self.assertFalse((await r.json())["settings"]["steamgriddb_api_key_set"])
        r = await self.client.get("/api/steam/status")
        self.assertFalse((await r.json())["steamgriddb"])

    async def test_artwork_route_checks_shortcut_first_and_skips_a_failing_kind(self) -> None:
        art = FakeArtSource()
        self.server.sgdb = art  # type: ignore[assignment]
        r = await self.client.post("/api/steam/shortcuts/570/artwork", json={"game_id": 7})
        self.assertEqual(r.status, 404)
        self.assertEqual(art.fetched, [])  # nothing downloaded for a non-shortcut
        self.fake.add_existing(111, "W", "/g/W.exe", "proton_11")
        r = await self.client.post("/api/steam/shortcuts/111/artwork", json={"game_id": 7})
        self.assertEqual(r.status, 200, await r.text())
        body = await r.json()
        self.assertEqual(body["applied"], ["capsule", "logo", "wide"])
        self.assertEqual(body["missing"], ["icon"])
        self.assertEqual(body["failed"], [{"kind": "hero", "error": "Image is too large"}])

    async def test_routes_need_auth_and_same_origin(self) -> None:
        (self.base / "root/g.exe").write_bytes(b"x")
        r = await self.client.post("/api/steam/shortcuts", json={"root": "t", "path": "g.exe", "name": "G"}, headers={"Origin": "http://evil.example"})
        self.assertEqual(r.status, 403)
        r = await self.client.post("/api/steam/shortcuts", json={"root": "t", "path": "g.exe", "name": "G"})
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual((await r.json())["shortcut"]["compat_tool"], "proton_11")
        r = await self.client.get("/api/steam/shortcuts/123")
        self.assertEqual(r.status, 502)
        r = await self.client.post("/api/steam/install/finish", json={"job_id": "nope"})
        self.assertEqual(r.status, 404)
        r = await self.client.post("/api/steam/install/start", json={"root": "t", "path": "g.exe", "name": "G", "compat_tool": "Loading…"})
        self.assertEqual(r.status, 400)
        self.client.session.cookie_jar.clear()
        for method, path in (
            ("GET", "/api/steam/status"),
            ("GET", "/api/steam/shortcuts"),
            ("POST", "/api/steam/shortcuts"),
            ("POST", "/api/steam/install/start"),
            ("POST", "/api/steam/run-in-prefix"),
            ("GET", "/api/steam/artwork/search?q=x"),
        ):
            r = await self.client.request(method, path, json={})
            self.assertEqual(r.status, 401, path)


if __name__ == "__main__":
    unittest.main()
