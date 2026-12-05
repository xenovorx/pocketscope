"""Tests for Phase 8a file safety: hidden files, protected folders, Trash."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))

from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.files import (  # noqa: E402
    FileError,
    FileManager,
    FileRoot,
    is_protected,
    protected_paths,
)
from pocketscope.server import PocketScopeServer  # noqa: E402

UID = os.getuid()


def make_steam_home(home: Path, library2: Path | None = None) -> Path:
    """A fake home with Decky, Steam (+ ~/.steam links) and a second library."""
    steam = home / ".local" / "share" / "Steam"
    for sub in ("steamapps/common/SomeGame", "steamapps/compatdata/123/pfx/drive_c", "userdata/1/config", "config"):
        (steam / sub).mkdir(parents=True)
    (home / ".steam").mkdir()
    (home / ".steam" / "steam").symlink_to(steam)
    (home / ".steam" / "root").symlink_to(steam)
    (home / "homebrew" / "plugins").mkdir(parents=True)
    for sub in (".config/someapp", ".ssh", ".var/app/org.example.App", ".local/share/flatpak", ".cache/x"):
        (home / sub).mkdir(parents=True)
    libs = [f'  "0"\n  {{\n    "path"    "{steam}"\n  }}']
    if library2 is not None:
        (library2 / "steamapps" / "common" / "Big Game").mkdir(parents=True)
        (library2 / "steamapps" / "compatdata").mkdir(parents=True)
        libs.append(f'  "1"\n  {{\n    "path"    "{library2}"\n  }}')
    (steam / "steamapps" / "libraryfolders.vdf").write_text(
        '"libraryfolders"\n{\n' + "\n".join(libs) + "\n}\n", encoding="utf-8"
    )
    return steam


class ProtectedPathsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self._tmp.name))
        self.home = self.base / "home"
        self.home.mkdir()
        self.lib2 = self.base / "mnt" / "Games"
        self.lib2.mkdir(parents=True)
        self.steam = make_steam_home(self.home, self.lib2)
        (self.lib2.parent / f".Trash-{UID}").mkdir()
        self.prot = protected_paths(self.home, extra_mounts=[str(self.lib2.parent)])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_each_protected_path(self) -> None:
        for p in (
            self.home / "homebrew",
            self.home / ".steam",
            self.steam,
            self.steam / "userdata",
            self.steam / "config",
            self.steam / "steamapps",
            self.steam / "steamapps" / "common",
            self.steam / "steamapps" / "compatdata",
            self.home / ".var" / "app",
            self.home / ".local" / "share" / "flatpak",
            self.home / ".config",
            self.home / ".ssh",
            self.lib2 / "steamapps",
            self.lib2 / "steamapps" / "common",
            self.lib2 / "steamapps" / "compatdata",
            self.lib2.parent / f".Trash-{UID}",
        ):
            with self.subTest(p=p):
                self.assertTrue(is_protected(str(p), self.prot))

    def test_ancestors_protected_children_not(self) -> None:
        self.assertTrue(is_protected(str(self.home / ".local"), self.prot))
        self.assertTrue(is_protected(str(self.home / ".local" / "share"), self.prot))
        self.assertTrue(is_protected(str(self.home / ".var"), self.prot))
        self.assertFalse(is_protected(str(self.steam / "steamapps" / "common" / "SomeGame"), self.prot))
        self.assertFalse(is_protected(str(self.home / ".config" / "someapp"), self.prot))
        self.assertFalse(is_protected(str(self.home / ".cache"), self.prot))
        self.assertFalse(is_protected(str(self.home / "homebrewery"), self.prot))
        self.assertFalse(is_protected(str(self.lib2 / "steamapps" / "common" / "Big Game"), self.prot))

    def test_config_fallback_for_libraryfolders(self) -> None:
        vdf = self.steam / "steamapps" / "libraryfolders.vdf"
        (self.steam / "config" / "libraryfolders.vdf").write_text(vdf.read_text(encoding="utf-8"), encoding="utf-8")
        vdf.unlink()
        prot = protected_paths(self.home)
        self.assertTrue(is_protected(str(self.lib2 / "steamapps" / "common"), prot))


class FileSafetyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self._tmp.name))
        self.home = self.base / "home"
        self.home.mkdir()
        self.mnt = self.base / "mnt"
        self.mnt.mkdir()
        self.steam = make_steam_home(self.home)
        (self.home / "Games" / "Hollow Quest").mkdir(parents=True)
        (self.home / "notes.txt").write_text("hi", encoding="utf-8")
        (self.home / ".hidden.txt").write_text("h", encoding="utf-8")
        (self.home / "SteamLink").symlink_to(self.steam)
        self.settings = SettingsStore(self.base / "settings")
        self.fm = FileManager(
            settings=self.settings,
            roots=[FileRoot("home", "Home", self.home), FileRoot("mnt", "Data", self.mnt)],
            home=self.home,
        )
        # The temp dir is one filesystem: fake /mnt as another drive.
        real_dev = self.fm._st_dev
        self.fm._st_dev = lambda p: 99 if str(p).startswith(str(self.mnt)) else real_dev(str(self.home))
        self.fm._ismount = lambda p: p in {str(self.mnt), "/"}

    def tearDown(self) -> None:
        for p in self.base.rglob("*"):
            try:
                if p.is_dir() and not p.is_symlink():
                    os.chmod(p, 0o755)
            except OSError:
                pass
        self._tmp.cleanup()

    def names(self, rel: str = "", root: str = "home") -> dict[str, dict]:
        return {e["name"]: e for e in self.fm.list_dir(root, rel)["entries"]}

    # ------------------------------------------------------------- hidden

    def test_hidden_files_hidden_by_default_and_switch_shows_them(self) -> None:
        names = self.names()
        self.assertNotIn(".local", names)
        self.assertNotIn(".hidden.txt", names)
        self.assertIn("Games", names)
        self.settings.update_user_settings({"show_hidden_files": True})
        names = self.names()
        self.assertIn(".local", names)
        self.assertIn(".hidden.txt", names)

    def test_no_settings_hides_and_hidden_paths_still_open(self) -> None:
        fm = FileManager(roots=[FileRoot("home", "Home", self.home)])
        self.assertNotIn(".config", {e["name"] for e in fm.list_dir("home", "")["entries"]})
        listing = self.fm.list_dir("home", ".local/share/Steam/steamapps/compatdata/123/pfx/drive_c")
        self.assertEqual(listing["path"], ".local/share/Steam/steamapps/compatdata/123/pfx/drive_c")

    # ------------------------------------------------------------- protected

    def test_protected_flags_in_listing(self) -> None:
        self.settings.update_user_settings({"show_hidden_files": True})
        names = self.names()
        self.assertTrue(names["homebrew"]["protected"])
        self.assertTrue(names[".local"]["protected"])
        self.assertTrue(names[".steam"]["protected"])
        self.assertFalse(names["Games"]["protected"])
        self.assertFalse(names[".cache"]["protected"])
        self.assertFalse(names["SteamLink"]["protected"])  # a link only
        steam_names = self.names(".steam")
        self.assertFalse(steam_names["steam"]["protected"])  # links inside ~/.steam
        common = self.names(".local/share/Steam/steamapps")
        self.assertTrue(common["common"]["protected"])
        self.assertFalse(self.names(".local/share/Steam/steamapps/common")["SomeGame"]["protected"])

    def test_rename_and_delete_refused_on_protected(self) -> None:
        for rel in ("homebrew", ".local", ".local/share/Steam", ".steam", ".config", ".ssh",
                    ".local/share/Steam/steamapps/common", ".local/share/Steam/userdata"):
            with self.subTest(rel=rel):
                with self.assertRaises(FileError) as ctx:
                    self.fm.delete("home", rel, permanent=True)
                self.assertEqual(ctx.exception.status, 403)
                with self.assertRaises(FileError):
                    self.fm.delete("home", rel)
                with self.assertRaises(FileError):
                    self.fm.rename("home", rel, "x")
        self.assertTrue((self.home / "homebrew").is_dir())

    def test_children_of_protected_are_deletable(self) -> None:
        self.fm.delete("home", ".local/share/Steam/steamapps/common/SomeGame", permanent=True)
        self.assertFalse((self.steam / "steamapps" / "common" / "SomeGame").exists())
        self.fm.rename("home", ".config/someapp", "otherapp")
        self.assertTrue((self.home / ".config" / "otherapp").is_dir())

    def test_symlink_to_steam_is_removable_and_target_untouched(self) -> None:
        self.fm.rename("home", "SteamLink", "SteamLink2")
        self.fm.delete("home", "SteamLink2", permanent=True)
        self.assertFalse(os.path.lexists(self.home / "SteamLink2"))
        self.assertTrue((self.steam / "steamapps").is_dir())
        # ~/.steam/steam is a link too: removable, Steam itself stays.
        self.fm.delete("home", ".steam/root", permanent=True)
        self.assertTrue(self.steam.is_dir())

    def test_trash_folder_on_other_mount_is_protected(self) -> None:
        (self.mnt / "file.bin").write_bytes(b"x")
        self.fm.delete("mnt", "file.bin")
        self.assertTrue((self.mnt / f".Trash-{UID}").is_dir())
        self.settings.update_user_settings({"show_hidden_files": True})
        self.assertTrue(self.names(root="mnt")[f".Trash-{UID}"]["protected"])
        with self.assertRaises(FileError):
            self.fm.delete("mnt", f".Trash-{UID}")
        with self.assertRaises(FileError):
            self.fm.rename("mnt", f".Trash-{UID}", "x")

    # ------------------------------------------------------------- trash

    def test_trash_same_filesystem_and_restore(self) -> None:
        res = self.fm.delete("home", "notes.txt")
        self.assertNotIn("/", res["trash_id"])
        trash = self.home / ".local" / "share" / "Trash"
        self.assertEqual((trash / "files" / "notes.txt").read_text(encoding="utf-8"), "hi")
        info = (trash / "info" / "notes.txt.trashinfo").read_text(encoding="utf-8")
        self.assertTrue(info.startswith("[Trash Info]\n"))
        self.assertIn(f"Path={self.home}/notes.txt\n", info)
        self.assertRegex(info, r"DeletionDate=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d")
        self.assertFalse((self.home / "notes.txt").exists())
        back = self.fm.restore(res["trash_id"])
        self.assertEqual(back, {"ok": True, "root": "home", "path": "notes.txt"})
        self.assertTrue((self.home / "notes.txt").exists())
        self.assertFalse((trash / "info" / "notes.txt.trashinfo").exists())
        with self.assertRaises(FileError) as ctx:
            self.fm.restore(res["trash_id"])
        self.assertEqual(ctx.exception.status, 404)

    def test_trash_path_is_url_encoded(self) -> None:
        (self.home / "Games" / "a b%.txt").write_text("x", encoding="utf-8")
        self.fm.delete("home", "Games/a b%.txt")
        info = (self.home / ".local/share/Trash/info/a b%.txt.trashinfo").read_text(encoding="utf-8")
        self.assertIn("Path=" + str(self.home).replace(" ", "%20") + "/Games/a%20b%25.txt", info)

    def test_trash_other_mount_relative_path(self) -> None:
        (self.mnt / "Games").mkdir()
        (self.mnt / "Games" / "big.iso").write_bytes(b"iso")
        res = self.fm.delete("mnt", "Games/big.iso")
        trash = self.mnt / f".Trash-{UID}"
        self.assertEqual(os.stat(trash).st_mode & 0o777, 0o700)
        self.assertTrue((trash / "files" / "big.iso").exists())
        info = (trash / "info" / "big.iso.trashinfo").read_text(encoding="utf-8")
        self.assertIn("Path=Games/big.iso\n", info)
        self.fm.restore(res["trash_id"])
        self.assertTrue((self.mnt / "Games" / "big.iso").exists())

    def test_disk_mounted_under_home_uses_its_own_trash(self) -> None:
        inner = self.home / "Disk2"
        inner.mkdir()
        (inner / "a.txt").write_text("a", encoding="utf-8")
        real_dev = self.fm._st_dev
        self.fm._st_dev = lambda p: 7 if str(p).startswith(str(inner)) else real_dev(str(self.home))
        self.fm._ismount = lambda p: p in {str(inner), "/"}
        self.fm.delete("home", "Disk2/a.txt")
        self.assertTrue((inner / f".Trash-{UID}" / "files" / "a.txt").exists())
        self.assertFalse((self.home / ".local" / "share" / "Trash" / "files" / "a.txt").exists())

    def test_name_clashes(self) -> None:
        ids = []
        for _ in range(3):
            (self.home / "notes.txt").write_text("hi", encoding="utf-8")
            ids.append(self.fm.delete("home", "notes.txt")["trash_id"])
        files = self.home / ".local/share/Trash/files"
        self.assertEqual(sorted(p.name for p in files.iterdir()), ["notes.txt", "notes.txt.2", "notes.txt.3"])
        info = self.home / ".local/share/Trash/info"
        self.assertTrue((info / "notes.txt.3.trashinfo").exists())
        self.fm.restore(ids[1])
        self.assertTrue((self.home / "notes.txt").exists())
        self.assertFalse((files / "notes.txt.2").exists())

    def test_rename_failure_removes_info_file(self) -> None:
        with mock.patch("pocketscope.files.os.rename", side_effect=OSError(18, "Invalid cross-device link")):
            with self.assertRaises(FileError) as ctx:
                self.fm.delete("home", "notes.txt")
        self.assertEqual(ctx.exception.status, 500)
        self.assertEqual(list((self.home / ".local/share/Trash/info").iterdir()), [])
        self.assertTrue((self.home / "notes.txt").exists())

    def test_restore_clash_with_file_and_dangling_symlink(self) -> None:
        res = self.fm.delete("home", "notes.txt")
        (self.home / "notes.txt").write_text("new", encoding="utf-8")
        with self.assertRaises(FileError) as ctx:
            self.fm.restore(res["trash_id"])
        self.assertEqual(ctx.exception.status, 409)
        (self.home / "notes.txt").unlink()
        (self.home / "notes.txt").symlink_to(self.home / "missing")
        with self.assertRaises(FileError) as ctx:
            self.fm.restore(res["trash_id"])
        self.assertEqual(ctx.exception.status, 409)
        self.assertTrue(os.path.islink(self.home / "notes.txt"))

    def test_restore_forged_ids(self) -> None:
        for bad, status in (("../../etc/passwd", 400), ("", 400), ("A" * 16, 404)):
            with self.subTest(bad=bad):
                with self.assertRaises(FileError) as ctx:
                    self.fm.restore(bad)
                self.assertEqual(ctx.exception.status, status)

    def test_trashing_inside_trash_refused(self) -> None:
        self.fm.delete("home", "notes.txt")
        with self.assertRaises(FileError) as ctx:
            self.fm.delete("home", ".local/share/Trash/files/notes.txt")
        self.assertEqual(ctx.exception.status, 400)
        self.fm.delete("home", ".local/share/Trash/files/notes.txt", permanent=True)
        self.assertFalse((self.home / ".local/share/Trash/files/notes.txt").exists())

    def test_permanent_delete(self) -> None:
        res = self.fm.delete("home", "Games", permanent=True)
        self.assertEqual(res, {"ok": True})
        self.assertFalse((self.home / "Games").exists())
        self.assertFalse((self.home / ".local/share/Trash").exists())

    def test_unwritable_mount_cannot_trash(self) -> None:
        (self.mnt / "ro.txt").write_text("x", encoding="utf-8")
        os.chmod(self.mnt, 0o555)
        try:
            with self.assertRaises(FileError) as ctx:
                self.fm.delete("mnt", "ro.txt")
        finally:
            os.chmod(self.mnt, 0o755)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.payload()["can_trash"], False)

    def test_trash_size_skips_symlinks_and_empty(self) -> None:
        big = self.home / "Games" / "Hollow Quest" / "data.pak"
        big.write_bytes(b"x" * 10000)
        (self.home / "Games" / "Hollow Quest" / "link").symlink_to(self.steam)
        self.fm.delete("home", "Games/Hollow Quest")
        (self.mnt / "m.bin").write_bytes(b"y" * 5000)
        self.fm.delete("mnt", "m.bin")
        info = self.fm.trash_info()
        self.assertEqual(info["items"], 2)
        self.assertGreaterEqual(info["size"], 15000)
        self.assertLess(info["size"], 200_000)  # Steam's tree behind the link isn't counted
        res = self.fm.empty_trash()
        self.assertEqual(res["removed"], 2)
        self.assertEqual(self.fm.trash_info(), {"size": 0, "items": 0})
        self.assertTrue((self.steam / "steamapps").is_dir())  # links weren't followed


class TrashRoutesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self._tmp.name))
        self.home = self.base / "home"
        self.home.mkdir()
        make_steam_home(self.home)
        (self.home / "a.txt").write_text("a", encoding="utf-8")
        self.settings = SettingsStore(self.base / "settings")
        self.fm = FileManager(settings=self.settings, roots=[FileRoot("home", "Home", self.home)], home=self.home)
        self.server = PocketScopeServer(self.settings, ROOT / "defaults" / "pwa", file_manager=self.fm)
        self.client = TestClient(TestServer(self.server.build_app()))
        await self.client.start_server()
        await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        await self.client.close()
        self._tmp.cleanup()

    async def test_delete_restore_trash_routes(self) -> None:
        r = await self.client.post("/api/fs/delete", json={"root": "home", "path": "a.txt"})
        self.assertEqual(r.status, 200)
        tid = (await r.json())["trash_id"]
        r = await self.client.get("/api/fs/trash")
        self.assertEqual((await r.json())["items"], 1)
        r = await self.client.post("/api/fs/restore", json={"trash_id": tid})
        self.assertEqual((await r.json())["path"], "a.txt")
        r = await self.client.post("/api/fs/restore", json={"trash_id": "../x"})
        self.assertEqual(r.status, 400)
        await self.client.post("/api/fs/delete", json={"root": "home", "path": "a.txt"})
        r = await self.client.post("/api/fs/trash/empty")
        self.assertEqual((await r.json())["removed"], 1)
        r = await self.client.post("/api/fs/delete", json={"root": "home", "path": "homebrew", "permanent": True})
        self.assertEqual(r.status, 403)
        self.assertIn("protects", (await r.json())["error"])

    async def test_settings_switch_and_cross_origin(self) -> None:
        r = await self.client.get("/api/settings")
        self.assertIs((await r.json())["settings"]["show_hidden_files"], False)
        r = await self.client.post("/api/settings", json={"show_hidden_files": True})
        self.assertIs((await r.json())["settings"]["show_hidden_files"], True)
        r = await self.client.post("/api/fs/restore", json={"trash_id": "x" * 16}, headers={"Origin": "http://evil.example"})
        self.assertEqual(r.status, 403)


if __name__ == "__main__":
    unittest.main()
