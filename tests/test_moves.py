"""Tests for Files → Move: same-drive renames and the cross-drive move job."""

from __future__ import annotations

import asyncio
import errno
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))

from pocketscope import moves  # noqa: E402
from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.files import FileError, FileManager, FileRoot  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402

IS_ROOT = os.geteuid() == 0


def _exdev(src: Path, dst: Path) -> None:
    raise OSError(errno.EXDEV, "Invalid cross-device link")


class MoveBase:
    def make_tree(self) -> None:
        self.home = self.base / "home"
        self.data = self.base / "data"
        self.home.mkdir()
        self.data.mkdir()
        game = self.home / "Games" / "Hollow Quest"
        (game / "bin").mkdir(parents=True)
        (game / "saves" / "empty").mkdir(parents=True)
        (game / "bin" / "game.AppImage").write_bytes(b"\x7fELF" + os.urandom(300_000))
        os.chmod(game / "bin" / "game.AppImage", 0o755)
        (game / "readme.txt").write_text("hello", encoding="utf-8")
        (game / "current").symlink_to("bin/game.AppImage")
        os.utime(game / "readme.txt", (1_600_000_000, 1_600_000_000))
        (self.home / "notes.txt").write_text("notes", encoding="utf-8")
        (self.data / "Games").mkdir()
        (self.home / "homebrew" / "plugins").mkdir(parents=True)


class FileManagerMoveTest(MoveBase, unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self._tmp.name))
        self.make_tree()
        self.fm = FileManager(
            roots=[FileRoot("home", "Home", self.home), FileRoot("data", "Data", self.data)],
            home=self.home,
        )

    def tearDown(self) -> None:
        for p in self.base.rglob("*"):
            if p.is_dir() and not p.is_symlink():
                os.chmod(p, 0o755)
        self._tmp.cleanup()

    def test_same_drive_file_and_folder_moves(self) -> None:
        res = self.fm.move(self.fm.plan_move("home", "notes.txt", "home", "Games"))
        self.assertEqual(res, {"ok": True, "root": "home", "path": "Games/notes.txt", "folder": "Games"})
        self.assertTrue((self.home / "Games" / "notes.txt").is_file())
        self.assertFalse((self.home / "notes.txt").exists())

        res = self.fm.move(self.fm.plan_move("home", "Games/Hollow Quest", "data", "Games"))
        self.assertEqual(res["root"], "data")
        self.assertEqual(res["path"], "Games/Hollow Quest")
        self.assertTrue((self.data / "Games" / "Hollow Quest" / "bin" / "game.AppImage").is_file())

        # Back to the top of a root (empty dest path).
        self.fm.move(self.fm.plan_move("data", "Games/Hollow Quest", "home", ""))
        self.assertTrue((self.home / "Hollow Quest").is_dir())

    def test_symlink_moves_as_itself(self) -> None:
        self.fm.move(self.fm.plan_move("home", "Games/Hollow Quest/current", "home", ""))
        link = self.home / "current"
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), "bin/game.AppImage")

    def test_refusals(self) -> None:
        (self.home / "Games" / "notes.txt").write_text("other", encoding="utf-8")
        cases = [
            (("home", "notes.txt", "home", "Games"), 409),  # already exists there
            (("home", "notes.txt", "home", ""), 400),  # already in that folder
            (("home", "Games", "home", "Games/Hollow Quest"), 400),  # into itself
            (("home", "Games", "home", "Games"), 400),  # onto itself
            (("home", "", "data", ""), 400),  # a root
            (("home", "missing.txt", "data", ""), 404),
            (("home", "notes.txt", "data", "nope"), 404),  # destination missing
            (("home", "notes.txt", "home", "Games/Hollow Quest/readme.txt"), 400),  # dest is a file
            (("home", "../x", "data", ""), 403),
            (("home", "notes.txt", "data", "../home"), 403),
            (("home", "homebrew", "data", ""), 403),  # protected
            (("nope", "notes.txt", "data", ""), 404),
        ]
        for args, status in cases:
            with self.subTest(args=args):
                with self.assertRaises(FileError) as ctx:
                    self.fm.plan_move(*args)
                self.assertEqual(ctx.exception.status, status)
        (self.home / ".pocketscope-move-x").mkdir()
        with self.assertRaises(FileError):
            self.fm.plan_move("home", ".pocketscope-move-x", "data", "")
        self.assertTrue((self.home / "notes.txt").is_file())

    @unittest.skipIf(IS_ROOT, "root ignores permissions")
    def test_unwritable_destination_refused(self) -> None:
        os.chmod(self.data / "Games", 0o555)
        with self.assertRaises(FileError) as ctx:
            self.fm.plan_move("home", "notes.txt", "data", "Games")
        self.assertEqual(ctx.exception.status, 403)

    def test_cross_drive_returns_none(self) -> None:
        self.fm._rename = _exdev
        self.assertIsNone(self.fm.move(self.fm.plan_move("home", "notes.txt", "data", "")))
        self.assertTrue((self.home / "notes.txt").exists())

    def test_scan_tree(self) -> None:
        scan = moves.scan_tree(self.home / "Games" / "Hollow Quest")
        self.assertEqual(scan.total, (self.home / "Games/Hollow Quest/bin/game.AppImage").stat().st_size + 5)
        self.assertEqual(scan.count, 7)  # top, bin, saves, empty, AppImage, readme, link
        self.assertTrue(scan.links)
        self.assertEqual(moves.scan_tree(self.home / "notes.txt"), moves.Scan(5, 1, False))

    def test_mount_points_refused(self) -> None:
        game = self.home / "Games" / "Hollow Quest"
        real_ismount = os.path.ismount
        with mock.patch("pocketscope.files.os.path.ismount", lambda p: str(p) == str(game) or real_ismount(p)):
            with self.assertRaises(FileError) as ctx:
                self.fm.plan_move("home", "Games/Hollow Quest", "data", "")
        self.assertIn("mount point", ctx.exception.message)

        # A drive mounted somewhere inside: scan refuses before copying.
        real_scandir = os.scandir

        class Entry:
            def __init__(self, e):
                self._e, self.name, self.path = e, e.name, e.path

            def stat(self, follow_symlinks=True):
                st = self._e.stat(follow_symlinks=follow_symlinks)
                if self.name != "saves":
                    return st
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev + 1, *tuple(st)[3:10]))

        class Scandir:
            def __init__(self, path):
                self._it = real_scandir(path)

            def __enter__(self):
                return (Entry(e) for e in self._it)

            def __exit__(self, *a):
                self._it.close()

        with mock.patch.object(moves.os, "scandir", Scandir):
            with self.assertRaises(FileError) as ctx:
                moves.scan_tree(game)
        self.assertIn("mount point", ctx.exception.message)

    @unittest.skipIf(IS_ROOT, "root ignores permissions")
    def test_unwritable_source_folder_refused(self) -> None:
        os.chmod(self.home / "Games", 0o555)
        with self.assertRaises(FileError) as ctx:
            self.fm.plan_move("home", "Games/Hollow Quest", "data", "")
        self.assertEqual(ctx.exception.status, 403)

    def test_default_roots_are_resolved(self) -> None:
        plan = self.fm.plan_move("", "notes.txt", "data", "")
        self.assertEqual(plan.src_root, "home")

    def test_busy_paths_refused(self) -> None:
        game = self.home / "Games" / "Hollow Quest"
        self.fm.moving["job1"] = (str(game), str(self.data / "Hollow Quest"))
        refused = [
            lambda: self.fm.plan_move("home", "notes.txt", "home", "Games/Hollow Quest"),  # into the source
            lambda: self.fm.plan_move("home", "Games", "data", "Games"),  # its parent
            lambda: self.fm.plan_move("home", "Games/Hollow Quest/readme.txt", "home", ""),  # out of it
            lambda: self.fm.rename("home", "Games/Hollow Quest", "x"),
            lambda: self.fm.rename("home", "Games", "x"),
            lambda: self.fm.delete("home", "Games/Hollow Quest/readme.txt", permanent=True),
            lambda: self.fm.mkdir("home", "Games/Hollow Quest", "new"),
            lambda: self.fm.mkdir("data", "", "Hollow Quest"),  # the destination's name
        ]
        for i, fn in enumerate(refused):
            with self.subTest(i=i):
                with self.assertRaises(FileError) as ctx:
                    fn()
                self.assertEqual(ctx.exception.status, 409)
                self.assertIn("being moved", ctx.exception.message)
        with self.assertRaises(FileError):
            self.fm.check_not_moving_into(game / "bin")
        # Neighbours stay usable.
        self.fm.move(self.fm.plan_move("home", "notes.txt", "data", ""))
        self.fm.mkdir("home", "Games", "Other")
        self.fm.check_not_moving_into(self.home / "Games")
        del self.fm.moving["job1"]
        self.fm.rename("home", "Games/Hollow Quest", "x")

    @unittest.skipIf(IS_ROOT, "root ignores permissions")
    def test_staging_with_read_only_folder_is_removed(self) -> None:
        staging = self.data / ".pocketscope-move-x"
        (staging / "Game" / "ro").mkdir(parents=True)
        (staging / "Game" / "ro" / "f").write_text("x", encoding="utf-8")
        os.chmod(staging / "Game" / "ro", 0o500)
        os.chmod(staging / "Game", 0o500)
        moves._rmtree_staging(staging)
        self.assertFalse(staging.exists())

    def test_scan_refuses_special_files(self) -> None:
        os.mkfifo(self.home / "Games" / "Hollow Quest" / "pipe")
        with self.assertRaises(FileError) as ctx:
            moves.scan_tree(self.home / "Games" / "Hollow Quest")
        self.assertIn("special file", ctx.exception.message)

    @unittest.skipIf(IS_ROOT, "root ignores permissions")
    def test_scan_refuses_what_it_could_not_remove_or_read(self) -> None:
        game = self.home / "Games" / "Hollow Quest"
        os.chmod(game / "saves", 0o555)
        with self.assertRaises(FileError) as ctx:
            moves.scan_tree(game)
        self.assertIn("can't remove", ctx.exception.message)
        os.chmod(game / "saves", 0o755)
        os.chmod(game / "readme.txt", 0o000)
        with self.assertRaises(FileError) as ctx:
            moves.scan_tree(game)
        self.assertIn("can't read", ctx.exception.message)


class MoveRoutesTest(MoveBase, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self._tmp.name))
        self.make_tree()
        self.settings = SettingsStore(self.base / "settings")
        self.fm = FileManager(
            settings=self.settings,
            roots=[FileRoot("home", "Home", self.home), FileRoot("data", "Data", self.data)],
            home=self.home,
            min_free_bytes=1024,
        )
        self.server = PocketScopeServer(
            self.settings, ROOT / "defaults" / "pwa", file_manager=self.fm, check_updates_on_start=False
        )
        self.client = TestClient(TestServer(self.server.build_app()))
        await self.client.start_server()
        r = await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)
        self.assertEqual(r.status, 302)

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        await self.client.close()
        for p in self.base.rglob("*"):
            if p.is_dir() and not p.is_symlink():
                os.chmod(p, 0o755)
        self._tmp.cleanup()

    async def post_move(self, root: str, path: str, dest_root: str, dest_path: str):
        return await self.client.post(
            "/api/fs/move", json={"root": root, "path": path, "dest_root": dest_root, "dest_path": dest_path}
        )

    async def wait_job(self, job_id: str, timeout: float = 10.0) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            r = await self.client.get(f"/api/jobs/{job_id}")
            job = (await r.json())["job"]
            if job["status"] not in ("queued", "running"):
                return job
            await asyncio.sleep(0.02)
        self.fail(f"job {job_id} timed out")

    def staging_left(self) -> list[str]:
        return [p.name for p in self.base.rglob(".pocketscope-*")]

    async def test_same_drive_route(self) -> None:
        r = await self.post_move("home", "notes.txt", "data", "Games")
        self.assertEqual(r.status, 200)
        self.assertEqual((await r.json())["path"], "Games/notes.txt")
        r = await self.post_move("home", "notes.txt", "data", "Games")
        self.assertEqual(r.status, 404)

    async def test_cross_drive_job_copies_everything_then_removes_original(self) -> None:
        self.fm._rename = _exdev
        src = self.home / "Games" / "Hollow Quest"
        app_bytes = (src / "bin" / "game.AppImage").read_bytes()
        r = await self.post_move("home", "Games/Hollow Quest", "data", "Games")
        self.assertEqual(r.status, 202)
        job = (await r.json())["job"]
        self.assertEqual(job["kind"], "move")
        self.assertEqual((job["root"], job["target"], job["path"]), ("data", "Games", "Games/Hollow Quest"))
        self.assertEqual(job["meta"]["src_root"], "home")
        self.assertEqual(job["meta"]["src_path"], "Games/Hollow Quest")
        job = await self.wait_job(job["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(job["percent"], 100)
        self.assertEqual(job["detail"], "Moved to Data / Games")

        dest = self.data / "Games" / "Hollow Quest"
        self.assertFalse(src.exists())
        self.assertEqual((dest / "bin" / "game.AppImage").read_bytes(), app_bytes)
        self.assertEqual(stat.S_IMODE((dest / "bin" / "game.AppImage").stat().st_mode), 0o755)
        self.assertEqual((dest / "readme.txt").read_text(encoding="utf-8"), "hello")
        self.assertEqual(int((dest / "readme.txt").stat().st_mtime), 1_600_000_000)
        self.assertTrue((dest / "current").is_symlink())
        self.assertEqual(os.readlink(dest / "current"), "bin/game.AppImage")
        self.assertTrue((dest / "saves" / "empty").is_dir())
        self.assertEqual(self.staging_left(), [])
        self.assertFalse(self.fm.moving)

    async def test_mode_bits_masked(self) -> None:
        self.fm._rename = _exdev
        os.chmod(self.home / "notes.txt", 0o4755)
        r = await self.post_move("home", "notes.txt", "data", "")
        job = await self.wait_job((await r.json())["job"]["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(stat.S_IMODE((self.data / "notes.txt").stat().st_mode), 0o755)

    async def test_default_roots_in_route_and_job(self) -> None:
        r = await self.post_move("", "notes.txt", "data", "")
        self.assertEqual((await r.json())["root"], "data")
        self.fm._rename = _exdev
        r = await self.post_move("", "Games/Hollow Quest", "data", "")
        job = (await r.json())["job"]
        self.assertEqual((job["root"], job["meta"]["src_root"]), ("data", "home"))
        await self.wait_job(job["id"])

    async def test_drive_without_links_fails_before_copying(self) -> None:
        self.fm._rename = _exdev
        copied = []
        real_copy = moves._Copier.copy

        def spy(self_, s, d):
            copied.append(s)
            real_copy(self_, s, d)

        with mock.patch.object(moves.os, "symlink", side_effect=OSError(errno.EPERM, "no links")), \
                mock.patch.object(moves._Copier, "copy", spy):
            r = await self.post_move("home", "Games/Hollow Quest", "data", "")
            job = await self.wait_job((await r.json())["job"]["id"])
        self.assertEqual(job["status"], "error")
        self.assertIn("can't hold links", job["error"])
        self.assertEqual(copied, [])
        self.assertTrue((self.home / "Games" / "Hollow Quest" / "current").is_symlink())
        self.assertEqual(self.staging_left(), [])

    async def test_busy_while_job_runs_and_cancel_refused_at_the_end(self) -> None:
        self.fm._rename = _exdev
        real_place = moves._place
        placing = asyncio.Event()
        loop = asyncio.get_running_loop()

        def slow_place(staging, plan):
            loop.call_soon_threadsafe(placing.set)
            time.sleep(0.4)
            real_place(staging, plan)

        with mock.patch.object(moves, "_place", slow_place):
            r = await self.post_move("home", "Games/Hollow Quest", "data", "")
            job_id = (await r.json())["job"]["id"]
            # Same-drive and other routes can't touch the source or the destination.
            for args in (("home", "notes.txt", "home", "Games/Hollow Quest"),
                         ("home", "Games", "data", "Games")):
                r2 = await self.post_move(*args)
                self.assertEqual(r2.status, 409, args)
                self.assertIn("being moved", (await r2.json())["error"])
            (self.home / "x").mkdir()
            (self.home / "x" / "Hollow Quest").mkdir()
            r2 = await self.post_move("home", "x/Hollow Quest", "data", "")  # same destination name
            self.assertEqual(r2.status, 409)
            self.assertIn("being moved", (await r2.json())["error"])
            r2 = await self.client.post("/api/fs/rename", json={"root": "home", "path": "Games", "new_name": "G"})
            self.assertEqual(r2.status, 409)
            await asyncio.wait_for(placing.wait(), 5)
            r = await self.client.post(f"/api/jobs/{job_id}/cancel")
            self.assertEqual(r.status, 409)
            self.assertIn("Too late", (await r.json())["error"])
            job = await self.wait_job(job_id)
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertTrue((self.data / "Hollow Quest" / "readme.txt").is_file())
        self.assertFalse((self.home / "Games" / "Hollow Quest").exists())
        self.assertFalse(self.fm.moving)
        # Free again once the job is done.
        r = await self.client.post("/api/fs/rename", json={"root": "home", "path": "Games", "new_name": "G"})
        self.assertEqual(r.status, 200)

    async def test_folder_another_job_works_in_is_refused(self) -> None:
        (self.data / "Inbox" / "iso").mkdir(parents=True)
        job = self.server.jobs.create("download", "Get big.iso", root="data", path="Inbox/iso", target="Inbox/iso")
        try:
            for path in ("Inbox", "Inbox/iso"):
                r = await self.post_move("data", path, "home", "")
                self.assertEqual(r.status, 409, path)
                self.assertIn("Get big.iso", (await r.json())["error"])
            # Moving into that folder, or a neighbour of it, is fine.
            (self.data / "Inbox" / "old.txt").write_text("o", encoding="utf-8")
            r = await self.post_move("data", "Inbox/old.txt", "data", "")
            self.assertEqual(r.status, 200)
            r = await self.post_move("home", "notes.txt", "data", "Inbox/iso")
            self.assertEqual(r.status, 200)
        finally:
            self.server.jobs.update(job["id"], status="done")

    async def test_cross_drive_single_file(self) -> None:
        self.fm._rename = _exdev
        r = await self.post_move("home", "notes.txt", "data", "")
        job = await self.wait_job((await r.json())["job"]["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual((self.data / "notes.txt").read_text(encoding="utf-8"), "notes")
        self.assertFalse((self.home / "notes.txt").exists())

    async def test_sendfile_fallback(self) -> None:
        self.fm._rename = _exdev
        with mock.patch.object(moves.os, "sendfile", side_effect=OSError(errno.EINVAL, "no")):
            r = await self.post_move("home", "Games/Hollow Quest", "data", "")
            job = await self.wait_job((await r.json())["job"]["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(
            (self.data / "Hollow Quest" / "bin" / "game.AppImage").stat().st_size,
            300_004,
        )

    async def test_cancel_keeps_original_and_cleans_staging(self) -> None:
        self.fm._rename = _exdev
        src = self.home / "Games" / "Hollow Quest"
        for i in range(40):
            (src / f"f{i}.bin").write_bytes(b"x" * 10)
        real_copy_file = moves._Copier.copy_file

        def slow_copy_file(self_, s, d, st):
            time.sleep(0.03)
            real_copy_file(self_, s, d, st)

        with mock.patch.object(moves._Copier, "copy_file", slow_copy_file):
            r = await self.post_move("home", "Games/Hollow Quest", "data", "")
            job_id = (await r.json())["job"]["id"]
            # A second move of the same folder (or something inside it) is refused.
            r2 = await self.post_move("home", "Games/Hollow Quest/readme.txt", "data", "")
            self.assertEqual(r2.status, 409)
            await asyncio.sleep(0.15)
            r = await self.client.post(f"/api/jobs/{job_id}/cancel")
            self.assertEqual(r.status, 200)
            job = await self.wait_job(job_id)
        self.assertEqual(job["status"], "cancelled")
        self.assertTrue((src / "bin" / "game.AppImage").is_file())
        self.assertEqual(len(list(src.glob("f*.bin"))), 40)
        self.assertFalse((self.data / "Hollow Quest").exists())
        self.assertEqual(self.staging_left(), [])
        self.assertFalse(self.fm.moving)

    async def test_changed_while_copying_moves_nothing(self) -> None:
        self.fm._rename = _exdev
        real_scan = moves.scan_tree

        def short_scan(src, ctx=None):
            scan = real_scan(src, ctx)
            return moves.Scan(scan.total - 1, scan.count, scan.links)

        with mock.patch.object(moves, "scan_tree", short_scan):
            r = await self.post_move("home", "Games/Hollow Quest", "data", "")
            job = await self.wait_job((await r.json())["job"]["id"])
        self.assertEqual(job["status"], "error")
        self.assertIn("changed while copying", job["error"])
        self.assertTrue((self.home / "Games" / "Hollow Quest" / "readme.txt").is_file())
        self.assertFalse((self.data / "Hollow Quest").exists())
        self.assertEqual(self.staging_left(), [])

    async def test_not_enough_space(self) -> None:
        self.fm._rename = _exdev
        self.fm.min_free_bytes = 1 << 62
        r = await self.post_move("home", "Games/Hollow Quest", "data", "")
        job = await self.wait_job((await r.json())["job"]["id"])
        self.assertEqual(job["status"], "error")
        self.assertIn("Not enough free space", job["error"])
        self.assertTrue((self.home / "Games" / "Hollow Quest").is_dir())
        self.assertEqual(self.staging_left(), [])

    async def test_special_file_job_error(self) -> None:
        self.fm._rename = _exdev
        os.mkfifo(self.home / "Games" / "Hollow Quest" / "pipe")
        r = await self.post_move("home", "Games/Hollow Quest", "data", "")
        job = await self.wait_job((await r.json())["job"]["id"])
        self.assertEqual(job["status"], "error")
        self.assertIn("special file", job["error"])
        self.assertTrue((self.home / "Games" / "Hollow Quest" / "pipe").exists())

    async def test_destination_appearing_meanwhile_moves_nothing(self) -> None:
        self.fm._rename = _exdev
        real_syncfs = moves._syncfs

        def sync_and_clash(folder) -> None:
            real_syncfs(folder)
            (self.data / "Hollow Quest").mkdir(exist_ok=True)

        with mock.patch.object(moves, "_syncfs", sync_and_clash):
            r = await self.post_move("home", "Games/Hollow Quest", "data", "")
            job = await self.wait_job((await r.json())["job"]["id"])
        self.assertEqual(job["status"], "error")
        self.assertIn("appeared", job["error"])
        self.assertTrue((self.home / "Games" / "Hollow Quest" / "readme.txt").is_file())
        self.assertEqual(list((self.data / "Hollow Quest").iterdir()), [])
        self.assertEqual(self.staging_left(), [])

    async def test_cancel_refused_once_copy_is_in_place(self) -> None:
        job = self.server.jobs.create("move", "Move x", meta={"no_cancel": True})
        r = await self.client.post(f"/api/jobs/{job['id']}/cancel")
        self.assertEqual(r.status, 409)
        self.assertIn("Too late to cancel", (await r.json())["error"])
        self.server.jobs.update(job["id"], status="done")

    async def test_interrupted_move_staging_removed_on_next_start(self) -> None:
        from pocketscope.jobs import JobManager

        staging = self.data / ".pocketscope-move-abc"
        (staging / "Hollow Quest").mkdir(parents=True)
        job = self.server.jobs.create("move", "Move Hollow Quest")
        self.server.jobs.update(job["id"], _cleanup=str(staging))
        self.server.jobs._save_now()
        JobManager(self.settings.dir)  # a restart: loads jobs.json, recovers
        self.assertFalse(staging.exists())
        self.assertTrue((self.home / "Games" / "Hollow Quest").is_dir())
        self.server.jobs.update(job["id"], status="done")

    async def test_cross_origin_refused(self) -> None:
        r = await self.client.post(
            "/api/fs/move",
            json={"root": "home", "path": "notes.txt", "dest_root": "data", "dest_path": ""},
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(r.status, 403)
        self.assertTrue((self.home / "notes.txt").exists())


if __name__ == "__main__":
    unittest.main()
