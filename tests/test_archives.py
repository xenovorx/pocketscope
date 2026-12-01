"""Tests for safe archive pre-inspection, extraction, and zip-slip protection."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))

from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.files import FileManager, FileRoot  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402


class TestArchiveExtraction(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root_dir = self.base / "root"
        self.outside_dir = self.base / "outside"
        self.settings_dir = self.base / "settings"
        self.root_dir.mkdir()
        self.outside_dir.mkdir()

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

    @staticmethod
    def _umask() -> int:
        mask = os.umask(0o022)
        os.umask(mask)
        return mask

    async def _wait_job(self, job_id: str) -> dict:
        for _ in range(80):
            r = await self.client.get(f"/api/fs/jobs/{job_id}")
            self.assertEqual(r.status, 200)
            job = (await r.json())["job"]
            if job["status"] != "running":
                return job
            await asyncio.sleep(0.05)
        self.fail(f"Job {job_id} timed out")

    async def test_zip_extract_folder_and_here_and_ws_updates(self) -> None:
        zpath = self.root_dir / "pack.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("sub/hello.txt", "world")
            zf.writestr("top.txt", "ok")

        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()  # hello

        r = await self.client.post("/api/fs/extract", json={"root": "test", "path": "pack.zip", "mode": "folder"})
        self.assertEqual(r.status, 202)
        job_id = (await r.json())["job"]["id"]
        job = await self._wait_job(job_id)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["name"], "pack.zip")
        self.assertEqual(job["target"], "pack")
        self.assertEqual((self.root_dir / "pack").stat().st_mode & 0o777, 0o777 & ~self._umask())
        self.assertEqual(job["files_total"], 2)
        self.assertEqual(job["percent"], 100)
        self.assertEqual((self.root_dir / "pack" / "sub" / "hello.txt").read_text(encoding="utf-8"), "world")
        self.assertEqual((self.root_dir / "pack" / "top.txt").read_text(encoding="utf-8"), "ok")

        # Verify WS got job_update frames
        seen_done = False
        while True:
            try:
                msg = await asyncio.wait_for(ws.receive_json(), timeout=0.3)
            except asyncio.TimeoutError:
                break
            if msg.get("type") == "job_update" and msg["job"]["id"] == job_id and msg["job"]["status"] == "done":
                seen_done = True
                break
        self.assertTrue(seen_done)
        await ws.close()

        # Extract here mode
        here_dir = self.root_dir / "here_box"
        here_dir.mkdir()
        shutil.copy2(zpath, here_dir / "pack.zip")
        r2 = await self.client.post("/api/fs/extract", json={"root": "test", "path": "here_box/pack.zip", "mode": "here"})
        self.assertEqual(r2.status, 202)
        job2 = await self._wait_job((await r2.json())["job"]["id"])
        self.assertEqual(job2["status"], "done")
        self.assertEqual((here_dir / "sub" / "hello.txt").read_text(encoding="utf-8"), "world")

    async def test_zip_slip_and_symlink_rejected(self) -> None:
        z_rel = self.root_dir / "slip.zip"
        with zipfile.ZipFile(z_rel, "w") as zf:
            zf.writestr("../escaped.txt", "bad")

        r1 = await self.client.post("/api/fs/extract", json={"root": "test", "path": "slip.zip", "mode": "here"})
        self.assertEqual(r1.status, 202)
        j1 = await self._wait_job((await r1.json())["job"]["id"])
        self.assertEqual(j1["status"], "error")
        self.assertFalse((self.base / "escaped.txt").exists())

        z_abs = self.root_dir / "abs.zip"
        with zipfile.ZipFile(z_abs, "w") as zf:
            zf.writestr("/tmp/pocketscope_abs_test.txt", "bad")

        r2 = await self.client.post("/api/fs/extract", json={"root": "test", "path": "abs.zip", "mode": "here"})
        self.assertEqual(r2.status, 202)
        j2 = await self._wait_job((await r2.json())["job"]["id"])
        self.assertEqual(j2["status"], "error")
        self.assertFalse(Path("/tmp/pocketscope_abs_test.txt").exists())

        z_sym = self.root_dir / "sym.zip"
        with zipfile.ZipFile(z_sym, "w") as zf:
            zi = zipfile.ZipInfo("link")
            zi.create_system = 3
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, str(self.outside_dir))

        r3 = await self.client.post("/api/fs/extract", json={"root": "test", "path": "sym.zip", "mode": "folder"})
        self.assertEqual(r3.status, 202)
        j3 = await self._wait_job((await r3.json())["job"]["id"])
        self.assertEqual(j3["status"], "error")

    async def test_tar_gz_and_tar_symlink_rejected(self) -> None:
        t_good = self.root_dir / "good.tar.gz"
        with tarfile.open(t_good, "w:gz") as tf:
            data = b"tar-content"
            ti = tarfile.TarInfo("dir/file.txt")
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))

        r1 = await self.client.post("/api/fs/extract", json={"root": "test", "path": "good.tar.gz", "mode": "folder"})
        self.assertEqual(r1.status, 202)
        j1 = await self._wait_job((await r1.json())["job"]["id"])
        self.assertEqual(j1["status"], "done")
        self.assertEqual((self.root_dir / "good" / "dir" / "file.txt").read_text(encoding="utf-8"), "tar-content")

        t_bad = self.root_dir / "bad.tar.gz"
        with tarfile.open(t_bad, "w:gz") as tf:
            ti = tarfile.TarInfo("badlink")
            ti.type = tarfile.SYMTYPE
            ti.linkname = "../../outside"
            tf.addfile(ti)

        r2 = await self.client.post("/api/fs/extract", json={"root": "test", "path": "bad.tar.gz", "mode": "here"})
        self.assertEqual(r2.status, 202)
        j2 = await self._wait_job((await r2.json())["job"]["id"])
        self.assertEqual(j2["status"], "error")

    async def test_7z_when_available_and_missing_rar_extractor(self) -> None:
        with mock.patch("pocketscope.archives.shutil.which", return_value=None):
            rar = self.root_dir / "test.rar"
            rar.write_bytes(b"Rar!\x1a\x07\x00")
            r_rar = await self.client.post("/api/fs/extract", json={"root": "test", "path": "test.rar", "mode": "folder"})
            self.assertEqual(r_rar.status, 501)

        p7z = shutil.which("7z")
        if p7z:
            src_dir = self.base / "src7z"
            src_dir.mkdir()
            (src_dir / "hello7z.txt").write_text("sevenzip", encoding="utf-8")
            arc_7z = self.root_dir / "sample.7z"
            subprocess.run([p7z, "a", str(arc_7z), str(src_dir / "hello7z.txt")], check=True, capture_output=True)
            r_7z = await self.client.post("/api/fs/extract", json={"root": "test", "path": "sample.7z", "mode": "folder"})
            self.assertEqual(r_7z.status, 202)
            j_7z = await self._wait_job((await r_7z.json())["job"]["id"])
            self.assertEqual(j_7z["status"], "done")
            self.assertEqual((self.root_dir / "sample" / "hello7z.txt").read_text(encoding="utf-8"), "sevenzip")

    async def test_oversized_archive_rejected_by_free_space_guard(self) -> None:
        zpath = self.root_dir / "guarded.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("a.txt", "hello")
        self.fm.min_free_bytes = 10**18
        r = await self.client.post("/api/fs/extract", json={"root": "test", "path": "guarded.zip", "mode": "folder"})
        self.assertEqual(r.status, 202)
        job = await self._wait_job((await r.json())["job"]["id"])
        self.assertEqual(job["status"], "error")
        self.assertIn("Insufficient free disk space", job["error"])
        self.assertFalse((self.root_dir / "guarded").exists())


if __name__ == "__main__":
    unittest.main()
