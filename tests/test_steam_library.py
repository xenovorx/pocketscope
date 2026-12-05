"""Phase 9a: the Library behind the install hub (kind, covers, Play, Rename,
Remove, Finish with a name, artwork chosen before the shortcut existed)."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "py_modules"))
sys.path.insert(0, str(ROOT / "tests"))

from pocketscope import steam_games as sg  # noqa: E402
from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.files import FileError, FileManager, FileRoot  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402
from test_steam_games import PNG, STEAMID, FakeArtSource, FakeProc, FakeSteam, SteamBase, write  # noqa: E402

ACCOUNT = str(int(STEAMID) - sg.STEAMID64_BASE)

CONFIG_VDF = """"InstallConfigStore"
{
\t"Software"
\t{
\t\t"Valve"
\t\t{
\t\t\t"Steam"
\t\t\t{
\t\t\t\t"CompatToolMapping"
\t\t\t\t{
\t\t\t\t\t"0"
\t\t\t\t\t{
\t\t\t\t\t\t"name"\t\t"proton_11"
\t\t\t\t\t\t"config"\t\t""
\t\t\t\t\t\t"priority"\t\t"75"
\t\t\t\t\t}
\t\t\t\t\t"3000000101"
\t\t\t\t\t{
\t\t\t\t\t\t"name"\t\t"GE-Proton11-16-x86_64"
\t\t\t\t\t\t"config"\t\t""
\t\t\t\t\t\t"priority"\t\t"250"
\t\t\t\t\t}
\t\t\t\t\t"3000000104"
\t\t\t\t\t{
\t\t\t\t\t\t"name"\t\t""
\t\t\t\t\t\t"config"\t\t""
\t\t\t\t\t\t"priority"\t\t"250"
\t\t\t\t\t}
\t\t\t\t\t"3000000105"
\t\t\t\t\t{
\t\t\t\t\t\t"name"\t\t"steamlinuxruntime_sniper"
\t\t\t\t\t}
\t\t\t\t}
\t\t\t\t"Other"
\t\t\t\t{
\t\t\t\t\t"3000000102"
\t\t\t\t\t{
\t\t\t\t\t\t"name"\t\t"proton_11"
\t\t\t\t\t}
\t\t\t\t}
\t\t\t}
\t\t}
\t}
}
"""


class TestCompatMapping(unittest.TestCase):
    def test_parse(self) -> None:
        m = sg.parse_compat_mapping(CONFIG_VDF)
        self.assertEqual(m[3000000101], "GE-Proton11-16-x86_64")
        self.assertEqual(m[3000000104], "")  # Steam default: still a Windows game
        self.assertNotIn(3000000102, m)  # outside CompatToolMapping
        self.assertEqual(sg._kind_from_tool(m[3000000104]), "windows")
        self.assertEqual(sg._kind_from_tool(m[3000000105]), "linux")
        self.assertIsNone(sg._kind_from_tool(None))
        self.assertEqual(sg.parse_compat_mapping('"x" { }'), {})
        self.assertEqual(sg.parse_compat_mapping('"CompatToolMapping" { "12" {'), {})


class LibraryBase(SteamBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        write(self.steam_root / "config/config.vdf", CONFIG_VDF.encode())
        self.grid = self.steam_root / "userdata" / ACCOUNT / "config" / "grid"
        self.grid.mkdir(parents=True)
        self.fake.add_existing(3000000101, "Mapped", "/g/a.exe", "GE-Proton11-16-x86_64")
        self.fake.add_existing(3000000102, "Prefix only", "/g/b.exe")
        self.fake.add_existing(3000000103, "Native", "/g/c.sh")
        self.fake.add_existing(3000000104, "Default tool", "/g/d.exe")
        (self.steam_root / "steamapps/compatdata/3000000102/pfx/drive_c").mkdir(parents=True)
        self.fake.shortcuts[3000000103]["last_played"] = 500


class TestLibraryList(LibraryBase):
    async def test_kind_and_covers_without_a_call_per_shortcut(self) -> None:
        write(self.grid / "3000000101p.png", PNG)
        old = write(self.grid / "3000000103p.png", PNG)
        os.utime(old, (1000, 1000))
        write(self.grid / "3000000103p.webp", b"RIFF....WEBP")  # newer: wins
        write(self.grid / "3000000102.png", PNG)  # wide, not a cover
        write(self.grid / "3000000104_hero.png", PNG)
        (self.grid / "3000000104p.jpg").symlink_to(self.grid / "3000000101p.png")  # links don't count
        items = await self.games.list_shortcuts()
        by = {s["appid"]: s for s in items}
        self.assertEqual(items[0]["appid"], 3000000103)  # recently played first
        self.assertEqual(by[3000000101]["kind"], "windows")
        self.assertEqual(by[3000000102]["kind"], "windows")  # from its compatdata
        self.assertEqual(by[3000000103]["kind"], "linux")
        self.assertEqual(by[3000000104]["kind"], "windows")  # "" = Steam's default Proton
        self.assertTrue(by[3000000101]["has_cover"])
        self.assertTrue(by[3000000103]["has_cover"])
        self.assertGreater(by[3000000103]["cover_v"], 1000)
        self.assertFalse(by[3000000102]["has_cover"])
        self.assertFalse(by[3000000104]["has_cover"])
        self.assertEqual(self.fake.names(), ["_JS_LIST", "_JS_STATUS"])  # no _JS_GET per shortcut
        await self.games.list_shortcuts()
        self.assertEqual(self.fake.names(), ["_JS_LIST", "_JS_STATUS", "_JS_LIST"])  # grid dir cached

    async def test_a_new_windows_shortcut_is_windows_before_steam_writes_config(self) -> None:
        exe = write(self.games_dir / "New Game/NewGame.exe", b"MZ" + b"\0" * 5000)
        info = await self.games.add_shortcut("games", "New Game/NewGame.exe", "New Game")
        by = {s["appid"]: s for s in await self.games.list_shortcuts()}
        self.assertEqual(by[info["appid"]]["kind"], "windows")
        self.assertTrue(exe.exists())

    async def test_list_without_a_signed_in_user_has_no_covers(self) -> None:
        orig = self.fake.js

        async def no_user(body: str, timeout: float = 10.0, **args: Any) -> Any:
            if body is sg._JS_STATUS:
                return {"steamid": None, "apps": True}
            return await orig(body, timeout=timeout, **args)

        self.games._js = no_user  # type: ignore[method-assign]
        items = await self.games.list_shortcuts()
        self.assertEqual(len(items), 4)
        self.assertFalse(any(s["has_cover"] for s in items))


class TestLibraryActions(LibraryBase):
    async def test_cover_only_for_shortcuts_and_cached_ids(self) -> None:
        write(self.grid / "3000000101p.webp", b"RIFF....WEBP")
        write(self.grid / "570p.png", PNG)  # a real Steam game's custom cover
        await self.games.list_shortcuts()
        n = len(self.fake.calls)
        self.assertEqual((await self.games.cover_file(3000000101)).name, "3000000101p.webp")
        with self.assertRaises(FileError) as cm:
            await self.games.cover_file(3000000102)  # a shortcut without a cover
        self.assertEqual(cm.exception.status, 404)
        self.assertEqual(len(self.fake.calls), n)  # no CEF call per image
        with self.assertRaises(FileError) as cm:
            await self.games.cover_file(570)
        self.assertEqual(cm.exception.status, 404)
        with self.assertRaises(FileError):
            await self.games.cover_file("../1")

    async def test_cover_ids_refresh_when_stale(self) -> None:
        await self.games.list_shortcuts()
        self.fake.add_existing(3000000200, "Added in Steam", "/g/e.exe")
        write(self.grid / "3000000200p.png", PNG)
        ts, ids = self.games._ids_cache  # type: ignore[misc]
        self.games._ids_cache = (ts - 10, ids)  # older than 5 s: a miss re-reads once
        self.assertEqual((await self.games.cover_file(3000000200)).name, "3000000200p.png")

    async def test_parallel_cover_requests_share_one_steam_call(self) -> None:
        for appid in (3000000101, 3000000102, 3000000103):
            write(self.grid / f"{appid}p.png", PNG)
        await self.games._grid_dir()
        n = len(self.fake.calls)
        found = await asyncio.gather(*(self.games.cover_file(a) for a in (3000000101, 3000000102, 3000000103)))
        self.assertEqual([f.name for f in found], ["3000000101p.png", "3000000102p.png", "3000000103p.png"])
        self.assertEqual([c for c, _ in self.fake.calls[n:]], ["_JS_LIST"])

    async def test_play_refused_while_running_or_starting(self) -> None:
        self.proc.set_running(42, True)
        with self.assertRaises(FileError) as cm:
            await self.games.play(3000000101)
        self.assertEqual(cm.exception.status, 409)
        self.proc.set_running(42, False)
        self.jobs.create("steam_install", "Install X", meta={"appid": 1, "stage": "installing"})
        with self.assertRaises(FileError) as cm:
            await self.games.play(3000000101)  # an installer is starting
        self.assertEqual(cm.exception.status, 409)
        self.assertNotIn("_JS_RUN", self.fake.names())

    async def test_play_starts_the_shortcut(self) -> None:
        res = await self.games.play(3000000101)
        self.assertEqual(res["appid"], 3000000101)
        self.assertEqual(self.fake.calls[-1], ("_JS_RUN", {"appid": 3000000101}))

    async def test_rename(self) -> None:
        res = await self.games.rename(3000000101, "  Hollow Quest\x07 ")
        self.assertEqual(res["shortcut"]["name"], "Hollow Quest")
        with self.assertRaises(FileError) as cm:
            await self.games.rename(3000000101, "  ")
        self.assertEqual(cm.exception.status, 400)

    async def test_remove_refusals_and_prefix_delete(self) -> None:
        compat = self.steam_root / "steamapps/compatdata/3000000102"
        with self.assertRaises(FileError) as cm:
            await self.games.remove(570)
        self.assertEqual(cm.exception.status, 404)
        self.proc.set_running(3000000102, True)
        with self.assertRaises(FileError) as cm:
            await self.games.remove(3000000102, delete_prefix=True)
        self.assertEqual(cm.exception.status, 409)
        self.proc.set_running(3000000102, False)
        job = self.jobs.create("steam_install", "Install B", meta={"appid": 3000000102, "stage": "pick_exe"})
        self.jobs.update(job["id"], status="interrupted")
        with self.assertRaises(FileError) as cm:
            await self.games.remove(3000000102, delete_prefix=True)
        self.assertEqual(cm.exception.status, 409)
        self.jobs.set_meta(job["id"], stage="finished")
        run = self.jobs.create("steam_prefix_run", "Run patch", meta={"appid": 3000000102, "temp_appid": 77})
        self.jobs.update(run["id"], status="done")
        with self.assertRaises(FileError):
            await self.games.remove(3000000102)  # its temp shortcut isn't removed yet
        self.jobs.set_meta(run["id"], temp_removed=True)
        self.assertTrue(compat.is_dir())
        res = await self.games.remove(3000000102, delete_prefix=True)
        self.assertTrue(res["prefix_deleted"])
        self.assertFalse(compat.exists())
        self.assertNotIn(3000000102, self.fake.shortcuts)

    async def test_remove_keeps_prefix_by_default_and_never_follows_a_link(self) -> None:
        elsewhere = self.base / "elsewhere"
        (elsewhere / "pfx").mkdir(parents=True)
        (self.steam_root / "steamapps/compatdata/3000000101").symlink_to(elsewhere)
        res = await self.games.remove(3000000101, delete_prefix=True)
        self.assertFalse(res["prefix_deleted"])
        self.assertTrue((elsewhere / "pfx").is_dir())
        res = await self.games.remove(3000000104)
        self.assertFalse(res["prefix_deleted"])

    async def test_add_command_shortcut_warms_ids_cache_and_kind(self) -> None:
        await self.games.list_shortcuts()
        exe = self.base / "flatpak"
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        exe.chmod(0o755)
        info = await self.games.add_command_shortcut("mGBA", str(exe), "run io.mgba.mGBA")
        appid = int(info["appid"])
        write(self.grid / f"{appid}p.png", PNG)
        n = len(self.fake.calls)
        self.assertEqual((await self.games.cover_file(appid)).name, f"{appid}p.png")
        self.assertNotIn("_JS_LIST", [c for c, _ in self.fake.calls[n:]])
        self.assertEqual(self.games._kinds.get(appid), "linux")
        self.assertEqual(await self.games.require_shortcut(appid), appid)


class TestFinishWithName(SteamBase):
    async def test_finish_renames_and_keeps_appid(self) -> None:
        write(self.home / "Downloads/setup_hollow_quest.exe", b"MZ" + b"\0" * 9000)

        async def on_run(appid: int) -> None:
            self.proc.set_running(appid, True)
            write(self.steam_root / f"steamapps/compatdata/{appid}/pfx/drive_c/Games/HQ/HollowQuest.exe", b"MZ" * 900)
            await asyncio.sleep(0.05)
            self.proc.set_running(appid, False)

        self.fake.on_run = on_run
        job = await self.games.start_install("home", "Downloads/setup_hollow_quest.exe", "setup hollow quest")
        for _ in range(200):
            if (self.jobs.raw(job["id"]) or {}).get("meta", {}).get("stage") == "pick_exe":
                break
            await asyncio.sleep(0.01)
        appid = job["meta"]["appid"]
        exe = self.steam_root / f"steamapps/compatdata/{appid}/pfx/drive_c/Games/HQ/HollowQuest.exe"
        res = await self.games.install_finish(job["id"], path=str(exe), name="Hollow Quest")
        self.assertEqual(res["shortcut"]["appid"], appid)
        self.assertEqual(self.fake.shortcuts[appid]["name"], "Hollow Quest")
        self.assertEqual(self.jobs.raw(job["id"])["meta"]["name"], "Hollow Quest")
        repoint = [a for n, a in self.fake.calls if n == "_JS_REPOINT"][-1]
        self.assertEqual(repoint["name"], "Hollow Quest")


class TestLibraryRoutes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        (self.base / "root").mkdir()
        self.steam_root = self.base / "steam"
        (self.steam_root / "steamapps/compatdata").mkdir(parents=True)
        self.grid = self.steam_root / "userdata" / ACCOUNT / "config" / "grid"
        self.grid.mkdir(parents=True)
        self.settings = SettingsStore(self.base / "settings")
        fm = FileManager(settings=self.settings, roots=[FileRoot(id="t", label="T", path=self.base / "root")])
        self.server = PocketScopeServer(self.settings, ROOT / "defaults" / "pwa", file_manager=fm)
        self.server.steam._steam_root = self.steam_root
        self.proc = FakeProc(self.base / "proc")
        self.server.steam.proc_dir = str(self.proc.dir)
        self.fake = FakeSteam(self.proc, self.steam_root)
        self.server.steam._js = self.fake.js  # type: ignore[method-assign]
        self.fake.add_existing(3000000101, "Hollow Quest", "/g/HQ.exe", "proton_11")
        (self.steam_root / "steamapps/compatdata/3000000101").mkdir()
        self.client = TestClient(TestServer(self.server.build_app()))
        await self.client.start_server()
        r = await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)
        self.assertEqual(r.status, 302)

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        await self.client.close()
        self._tmp.cleanup()

    async def test_cover_route_etag_and_type(self) -> None:
        write(self.grid / "3000000101p.webp", b"RIFF....WEBP")
        r = await self.client.get("/api/steam/shortcuts")
        sc = (await r.json())["shortcuts"][0]
        self.assertTrue(sc["has_cover"])
        self.assertEqual(sc["kind"], "windows")
        r = await self.client.get(f"/api/steam/shortcuts/3000000101/cover?v={sc['cover_v']}")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers["Content-Type"], "image/webp")
        self.assertEqual(r.headers["Cache-Control"], "no-cache")
        etag = r.headers["ETag"]
        self.assertEqual(await r.read(), b"RIFF....WEBP")
        r = await self.client.get("/api/steam/shortcuts/3000000101/cover", headers={"If-None-Match": etag})
        self.assertEqual(r.status, 304)
        time.sleep(0.01)
        write(self.grid / "3000000101p.webp", b"RIFF..NEW.WEBP")  # Change cover
        r = await self.client.get("/api/steam/shortcuts/3000000101/cover", headers={"If-None-Match": etag})
        self.assertEqual(r.status, 200)
        r = await self.client.get("/api/steam/shortcuts/570/cover")
        self.assertEqual(r.status, 404)

    async def test_play_rename_remove_routes(self) -> None:
        r = await self.client.post("/api/steam/shortcuts/3000000101/play", json={})
        self.assertEqual(r.status, 200, await r.text())
        self.proc.set_running(3000000101, True)
        r = await self.client.post("/api/steam/shortcuts/3000000101/play", json={})
        self.assertEqual(r.status, 409)
        r = await self.client.post("/api/steam/shortcuts/3000000101/remove", json={"delete_prefix": True})
        self.assertEqual(r.status, 409)
        self.proc.set_running(3000000101, False)
        r = await self.client.post("/api/steam/shortcuts/3000000101/rename", json={"name": "HQ"})
        self.assertEqual((await r.json())["shortcut"]["name"], "HQ")
        r = await self.client.post("/api/steam/shortcuts/3000000101/rename", json={"name": ""})
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/steam/shortcuts/3000000101/remove", json={})
        self.assertEqual(r.status, 200)
        self.assertEqual(self.fake.shortcuts, {})

    async def test_artwork_picks_override_the_top_image(self) -> None:
        art = FakeArtSource()
        self.server.sgdb = art  # type: ignore[assignment]
        pick = "https://cdn2.steamgriddb.com/my-capsule.png"
        r = await self.client.post(
            "/api/steam/shortcuts/3000000101/artwork", json={"game_id": 7, "pick": {"capsule": pick}}
        )
        body = await r.json()
        self.assertIn("capsule", body["applied"])
        self.assertIn(pick, art.fetched)
        self.assertNotIn("https://cdn2.steamgriddb.com/capsule.png", art.fetched)
        self.assertIn("https://cdn2.steamgriddb.com/wide.png", art.fetched)

    async def test_new_routes_need_auth_and_same_origin(self) -> None:
        for path in ("play", "rename", "remove"):
            r = await self.client.post(
                f"/api/steam/shortcuts/3000000101/{path}", json={"name": "x"}, headers={"Origin": "http://evil.example"}
            )
            self.assertEqual(r.status, 403, path)
        self.client.session.cookie_jar.clear()
        for method, path in (
            ("GET", "/api/steam/shortcuts/3000000101/cover"),
            ("POST", "/api/steam/shortcuts/3000000101/play"),
            ("POST", "/api/steam/shortcuts/3000000101/rename"),
            ("POST", "/api/steam/shortcuts/3000000101/remove"),
        ):
            r = await self.client.request(method, path, json={})
            self.assertEqual(r.status, 401, path)
        self.assertNotIn("_JS_RUN", self.fake.names())


if __name__ == "__main__":
    unittest.main()
