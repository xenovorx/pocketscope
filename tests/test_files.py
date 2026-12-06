"""Tests for root-jailed file management, streamed uploads, and downloads."""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))

from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.files import FileManager, FileRoot  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402


class TestFileManagerRoutes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root_dir = self.base / "root"
        self.outside_dir = self.base / "outside"
        self.settings_dir = self.base / "settings"
        self.root_dir.mkdir()
        self.outside_dir.mkdir()

        (self.outside_dir / "secret.txt").write_text("do-not-read", encoding="utf-8")
        (self.root_dir / "alpha.txt").write_text("0123456789abcdef", encoding="utf-8")
        (self.root_dir / "bundle.zip").write_bytes(b"placeholder")
        (self.root_dir / "ZedDir").mkdir()

        self.settings = SettingsStore(self.settings_dir)
        self.fm = FileManager(
            settings=self.settings,
            roots=[FileRoot(id="test", label="Test", path=self.root_dir)],
            min_free_bytes=1024,
        )
        self.server = PocketScopeServer(self.settings, ROOT / "defaults" / "pwa", file_manager=self.fm)
        self.client = TestClient(TestServer(self.server.build_app()))
        await self.client.start_server()
        r_pair = await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)
        self.assertEqual(r_pair.status, 302)

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        await self.client.close()
        self._tmp.cleanup()

    async def test_list_sorting_and_archive_flag(self) -> None:
        r = await self.client.get("/api/fs/list?root=test")
        self.assertEqual(r.status, 200)
        data = await r.json()
        self.assertEqual(data["root"], "test")
        self.assertIn("free_bytes", data["disk"])
        names = [e["name"] for e in data["entries"]]
        self.assertEqual(names, ["ZedDir", "alpha.txt", "bundle.zip"])
        self.assertTrue(data["entries"][0]["is_dir"])
        self.assertTrue(data["entries"][2]["is_archive"])

    async def test_traversal_and_symlink_escapes_blocked(self) -> None:
        for bad in ("../outside/secret.txt", "ZedDir/../../outside/secret.txt", "a\\b", "bad\x00name"):
            r = await self.client.get("/api/fs/list", params={"root": "test", "path": bad})
            self.assertIn(r.status, {400, 403}, f"Expected block for {bad!r}, got {r.status}")

        escape_link = self.root_dir / "escape_dir"
        escape_link.symlink_to(self.outside_dir)
        file_link = self.root_dir / "escape_file"
        file_link.symlink_to(self.outside_dir / "secret.txt")

        r_dir = await self.client.get("/api/fs/list", params={"root": "test", "path": "escape_dir"})
        self.assertEqual(r_dir.status, 403)

        r_dl = await self.client.get("/api/fs/download", params={"root": "test", "path": "escape_file"})
        self.assertEqual(r_dl.status, 403)

        r_mk = await self.client.post("/api/fs/mkdir", json={"root": "test", "path": "escape_dir", "name": "x"})
        self.assertEqual(r_mk.status, 403)

        r_del_inside = await self.client.post("/api/fs/delete", json={"root": "test", "path": "escape_dir/secret.txt"})
        self.assertEqual(r_del_inside.status, 403)
        self.assertTrue((self.outside_dir / "secret.txt").exists())

        # Deleting the symlink itself removes only the link, not outside_dir
        r_del_link = await self.client.post("/api/fs/delete", json={"root": "test", "path": "escape_dir"})
        self.assertEqual(r_del_link.status, 200)
        self.assertFalse(escape_link.is_symlink())
        self.assertTrue((self.outside_dir / "secret.txt").exists())

    async def test_refuse_root_rename_or_delete(self) -> None:
        r_del = await self.client.post("/api/fs/delete", json={"root": "test", "path": ""})
        self.assertEqual(r_del.status, 400)
        r_ren = await self.client.post("/api/fs/rename", json={"root": "test", "path": "", "new_name": "other"})
        self.assertEqual(r_ren.status, 400)

    async def test_streamed_large_upload_and_low_space_part_cleanup(self) -> None:
        payload = b"P" * (3 * 1024 * 1024)  # 3 MiB (> 2 MiB JSON limit)
        form = aiohttp.FormData()
        form.add_field("file", io.BytesIO(payload), filename="big.bin", content_type="application/octet-stream")
        r_up = await self.client.post("/api/fs/upload?root=test&path=ZedDir", data=form)
        self.assertEqual(r_up.status, 200)
        dest = self.root_dir / "ZedDir" / "big.bin"
        self.assertEqual(dest.stat().st_size, len(payload))

        # Trigger free-space guard and confirm zero leftover .part files
        self.fm.min_free_bytes = 10**18
        form2 = aiohttp.FormData()
        form2.add_field("file", io.BytesIO(b"hello"), filename="blocked.bin")
        r_low = await self.client.post("/api/fs/upload?root=test", data=form2)
        self.assertEqual(r_low.status, 507)
        leftover_parts = [p.name for p in self.root_dir.iterdir() if ".pocketscope.part" in p.name]
        self.assertEqual(leftover_parts, [])

    async def test_download_headers_and_range(self) -> None:
        r_full = await self.client.get("/api/fs/download?root=test&path=alpha.txt")
        self.assertEqual(r_full.status, 200)
        self.assertIn("attachment;", r_full.headers.get("Content-Disposition", ""))
        self.assertEqual(await r_full.read(), b"0123456789abcdef")

        r_range = await self.client.get(
            "/api/fs/download?root=test&path=alpha.txt",
            headers={"Range": "bytes=0-9"},
        )
        self.assertEqual(r_range.status, 206)
        self.assertEqual(await r_range.read(), b"0123456789")

    async def test_mkdir_rename_delete_flow(self) -> None:
        r_mk = await self.client.post("/api/fs/mkdir", json={"root": "test", "path": "", "name": "NewFolder"})
        self.assertEqual(r_mk.status, 200)
        self.assertTrue((self.root_dir / "NewFolder").is_dir())

        r_mk_dup = await self.client.post("/api/fs/mkdir", json={"root": "test", "path": "", "name": "NewFolder"})
        self.assertEqual(r_mk_dup.status, 409)

        r_ren = await self.client.post(
            "/api/fs/rename",
            json={"root": "test", "path": "NewFolder", "new_name": "RenamedFolder"},
        )
        self.assertEqual(r_ren.status, 200)
        self.assertTrue((self.root_dir / "RenamedFolder").is_dir())

        # Collision on rename
        r_ren_col = await self.client.post(
            "/api/fs/rename",
            json={"root": "test", "path": "RenamedFolder", "new_name": "ZedDir"},
        )
        self.assertEqual(r_ren_col.status, 409)

        (self.root_dir / "RenamedFolder" / "inner.txt").write_text("hi", encoding="utf-8")
        r_del = await self.client.post("/api/fs/delete", json={"root": "test", "path": "RenamedFolder"})
        self.assertEqual(r_del.status, 200)
        self.assertFalse((self.root_dir / "RenamedFolder").exists())

    async def test_get_roots_marks_home_root(self) -> None:
        home_dir = self.base / "fake_home"
        sub_home = home_dir / "Games"
        drive_dir = self.base / "sd_card"
        sub_home.mkdir(parents=True)
        drive_dir.mkdir()
        fm = FileManager(
            settings=self.settings,
            roots=[
                FileRoot(id="home", label="Home", path=home_dir),
                FileRoot(id="parent", label="Base", path=self.base),
                FileRoot(id="sd-card", label="SD Card", path=drive_dir),
            ],
            home=home_dir,
        )
        by_id = {r["id"]: r for r in fm.get_roots()}
        self.assertTrue(by_id["home"]["is_home"])
        self.assertTrue(by_id["parent"]["is_home"])
        self.assertFalse(by_id["sd-card"]["is_home"])


if __name__ == "__main__":
    unittest.main()
