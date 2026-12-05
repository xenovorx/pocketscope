"""Tests for AppImage / Linux port installs, updates and rollbacks (apps.py,
releases.py)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import ssl
import stat
import struct
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))

from pocketscope import releases as rel_mod  # noqa: E402
from pocketscope.apps import (  # noqa: E402
    AppManager,
    check_appimage,
    file_manifest,
    path_in_use,
    proc_snapshot,
    user_files,
)
from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.downloads import DownloadManager  # noqa: E402
from pocketscope.files import FileError, FileManager, FileRoot  # noqa: E402
from pocketscope.jobs import JobManager  # noqa: E402
from pocketscope.releases import (  # noqa: E402
    ReleaseResolver,
    asset_pattern,
    excluded_asset,
    filter_assets,
    match_pattern,
    parse_source,
)
from pocketscope.server import PocketScopeServer  # noqa: E402

BLOCKED = "127.0.0.2"


def blocked(ip: str) -> bool:
    return ip == BLOCKED


def fake_elf(machine: int = 0x3E, cls: int = 2, magic: bytes = b"AI\x02", payload: bytes = b"hsqs",
             tail: bytes = b"") -> bytes:
    """64-byte ELF header + section headers ending at 192 + a payload."""
    head = bytearray(64)
    head[0:4] = b"\x7fELF"
    head[4] = cls
    head[5] = 1
    head[6] = 1
    head[8 : 8 + len(magic)] = magic
    struct.pack_into("<H", head, 16, 2)
    struct.pack_into("<H", head, 18, machine)
    struct.pack_into("<Q", head, 0x28, 128)
    struct.pack_into("<HH", head, 0x3A, 64, 1)
    return bytes(head) + b"\0" * 128 + payload + b"\0" * 64 + tail


async def _wait_for(pred, timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.02)


def tar_gz(files: dict[str, tuple[bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, (data, mode) in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            info.mtime = 1_700_000_000
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)  # no Unix modes, like many Windows-made zips
    return buf.getvalue()


# ------------------------------------------------------------ pure functions


class TestReleaseParsing(unittest.TestCase):
    def test_github_urls(self) -> None:
        for url, repo, tag, asset in (
            ("https://github.com/o/r", "o/r", None, None),
            ("https://github.com/o/r.git", "o/r", None, None),
            ("https://github.com/o/r/releases", "o/r", None, None),
            ("https://github.com/o/r/releases/latest", "o/r", None, None),
            ("https://github.com/o/r/releases/tag/v1.2.3", "o/r", "v1.2.3", None),
            ("https://github.com/o/r/releases/download/v1/Foo-x86_64.AppImage", "o/r", "v1", "Foo-x86_64.AppImage"),
        ):
            src = parse_source(url, blocked)
            self.assertEqual((src["type"], src["repo"], src["tag"], src["asset"]), ("github", repo, tag, asset), url)
        with self.assertRaises(FileError):
            parse_source("https://github.com/o/r/issues/3", blocked)

    def test_gitlab_forgejo_and_direct(self) -> None:
        src = parse_source("https://gitlab.com/group/sub/proj/-/releases/v2.0", blocked)
        self.assertEqual((src["type"], src["repo"], src["tag"]), ("gitlab", "group/sub/proj", "v2.0"))
        src = parse_source("https://gitlab.com/group/proj", blocked)
        self.assertEqual((src["type"], src["repo"], src["tag"]), ("gitlab", "group/proj", None))
        src = parse_source("https://git.example.org/g/p/-/releases", blocked)
        self.assertEqual((src["type"], src["repo"]), ("gitlab", "g/p"))
        src = parse_source("https://gitlab.com/g/p/-/raw/main/Game.AppImage", blocked)
        self.assertEqual((src["type"], src["asset"]), ("direct", "Game.AppImage"))
        src = parse_source("https://codeberg.org/o/r", blocked)
        self.assertEqual((src["type"], src["repo"]), ("forgejo", "o/r"))
        src = parse_source("https://git.example.net/o/r/releases/tag/1.0", blocked)
        self.assertEqual((src["type"], src["repo"], src["tag"]), ("forgejo", "o/r", "1.0"))
        src = parse_source("https://example.com/files/Thing-1.0.AppImage?x=1", blocked)
        self.assertEqual((src["type"], src["asset"]), ("direct", "Thing-1.0.AppImage"))

    def test_ssrf_guard_on_parse(self) -> None:
        for url in ("http://localhost/x.AppImage", f"http://{BLOCKED}/x.AppImage", "file:///etc/passwd",
                    "ftp://example.com/x"):
            with self.assertRaises(FileError, msg=url) as cm:
                parse_source(url, blocked)
            self.assertIn(cm.exception.status, (400, 403))

    def test_asset_filter(self) -> None:
        names = [
            "Foo-1.0-x86_64.AppImage",
            "Foo-1.0-aarch64.AppImage",
            "Foo-1.0-Win64.zip",
            "Foo-1.0-Mac.zip",
            "Foo-1.0-macos-universal.tar.gz",
            "Foo-1.0-darwin-amd64.tar.gz",
            "Foo-1.0-arm64.tar.gz",
            "Foo-1.0-linux-x86_64.tar.gz",
            "Foo-1.0-i686.AppImage",
            "Foo-1.0.AppImage.zsync",
            "SHA256SUMS",
            "Foo-1.0-x86_64.flatpak",
            "Darwinia-linux.tar.gz",
            "Winter-linux.zip",
            "Foo-1.0-source.tar.gz",
        ]
        got = filter_assets([{"name": n, "url": f"https://x/{n}"} for n in names])
        self.assertEqual(
            [a["name"] for a in got],
            [
                "Foo-1.0-x86_64.AppImage",
                "Foo-1.0-linux-x86_64.tar.gz",
                "Darwinia-linux.tar.gz",
                "Winter-linux.zip",
                "Foo-1.0-x86_64.flatpak",
            ],
        )
        self.assertFalse(got[-1]["installable"])
        self.assertTrue(excluded_asset("Game-WIN.zip"))
        self.assertFalse(excluded_asset("Darwinia.AppImage"))
        self.assertTrue(excluded_asset("Game-x86.AppImage"))
        self.assertFalse(excluded_asset("Game-x86-64.AppImage"))

    def test_asset_pattern(self) -> None:
        pat = asset_pattern("Foo-1.2.3-x86_64.AppImage")
        self.assertTrue(match_pattern(pat, "Foo-1.10.0-x86_64.AppImage"))
        self.assertTrue(match_pattern(pat, "foo-2.0-x86_64.appimage"))
        self.assertFalse(match_pattern(pat, "Foo-1.2.3-aarch64.AppImage"))
        self.assertFalse(match_pattern(pat, "Bar-1.2.3-x86_64.AppImage"))
        pat = asset_pattern("Eden-nightly-2026-11-12-a1b2c3d-x86_64.AppImage")
        self.assertTrue(match_pattern(pat, "Eden-nightly-2026-12-01-0f9e8d7c-x86_64.AppImage"))
        self.assertFalse(match_pattern("", "x"))
        self.assertFalse(match_pattern("(", "x"))


class TestAppImageCheck(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def check(self, data: bytes) -> dict:
        p = self.dir / "x.AppImage"
        p.write_bytes(data)
        return check_appimage(p)

    def test_accepts_type2_and_squashfs_and_dwarfs(self) -> None:
        self.assertEqual(self.check(fake_elf())["type"], 2)
        self.assertEqual(self.check(fake_elf(magic=b"AI\x01", payload=b""))["type"], 1)
        self.assertEqual(self.check(fake_elf(magic=b"\0\0\0", payload=b"hsqs"))["payload"], "squashfs")
        self.assertEqual(self.check(fake_elf(magic=b"\0\0\0", payload=b"DWARFS"))["payload"], "dwarfs")

    def test_refuses_arm_32bit_plain_elf_and_scripts(self) -> None:
        for data in (
            fake_elf(machine=0xB7),  # aarch64
            fake_elf(cls=1),  # 32-bit
            fake_elf(magic=b"\0\0\0", payload=b"nope"),  # plain ELF, no AppImage marks
            b"#!/bin/sh\ntouch marker\n" + b"\0" * 100,
            b"short",
        ):
            with self.assertRaises(FileError) as cm:
                self.check(data)
            self.assertEqual(cm.exception.status, 415)


class TestProcAndManifest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_running_appimage_by_environ_exe_and_folder(self) -> None:
        app = self.base / "AppImages" / "foo.AppImage"
        app.parent.mkdir()
        app.write_bytes(b"x")
        proc = self.base / "proc"
        (proc / "100").mkdir(parents=True)
        (proc / "100" / "environ").write_bytes(b"HOME=/h\x00APPIMAGE=" + str(app).encode() + b"\x00X=1\x00")
        (proc / "100" / "cmdline").write_bytes(b"/tmp/.mount_fooAbC/AppRun\x00")
        self.assertTrue(path_in_use(app, proc_snapshot(str(proc))))
        other = app.with_name("bar.AppImage")
        other.write_bytes(b"x")
        self.assertFalse(path_in_use(other, proc_snapshot(str(proc))))
        port = self.base / "Ports" / "Game"
        port.mkdir(parents=True)
        (proc / "200").mkdir()
        os.symlink(port / "game.x86_64", proc / "200" / "exe")
        self.assertTrue(path_in_use(port, proc_snapshot(str(proc))))

    def test_user_files(self) -> None:
        port = self.base / "Game"
        (port / "data").mkdir(parents=True)
        (port / "data" / "a.bin").write_bytes(b"a")
        (port / "config.ini").write_text("x=1")
        man = file_manifest(port)
        (port / "config.ini").write_text("x=22")
        (port / "user").mkdir()
        (port / "user" / "save.dat").write_bytes(b"s")
        (port / "empty").mkdir()
        os.symlink("/etc/passwd", port / "escape")
        files, dirs = user_files(port, man)
        self.assertEqual(sorted(files), ["config.ini", "user/save.dat"])
        self.assertEqual(dirs, ["empty"])


# ------------------------------------------------------------- the manager


class FakeForge:
    """GitHub / Forgejo / GitLab release APIs and their files, on 127.0.0.1."""

    def __init__(self) -> None:
        self.releases: dict[str, dict] = {}  # repo -> GitHub-style release
        self.files: dict[str, bytes] = {}
        self.api_calls = 0
        self.base = ""

    def add(self, repo: str, tag: str, files: dict[str, bytes], digests: dict[str, str] | None = None) -> None:
        self.files.update(files)
        self.releases[repo] = {
            "tag_name": tag,
            "name": f"Release {tag}",
            "published_at": "2026-12-01T00:00:00Z",
            "html_url": f"https://github.com/{repo}/releases/tag/{tag}",
            "assets": [
                {"name": n, "size": len(d), "browser_download_url": f"{self.base}/dl/{n}",
                 **({"digest": digests[n]} if digests and n in digests else {})}
                for n, d in files.items()
            ],
        }

    def app(self) -> web.Application:
        async def gh_latest(request: web.Request) -> web.StreamResponse:
            self.api_calls += 1
            repo = f"{request.match_info['o']}/{request.match_info['r']}"
            if repo == "o/limited":
                return web.json_response({"message": "rate"}, status=403,
                                         headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1900000000"})
            if repo == "o/moved":
                raise web.HTTPMovedPermanently(f"http://{BLOCKED}:1/repos/o/r/releases/latest")
            rel = self.releases.get(repo)
            if rel is None:
                return web.json_response({"message": "Not Found"}, status=404)
            return web.json_response(rel)

        async def fj_latest(request: web.Request) -> web.StreamResponse:
            self.api_calls += 1
            return web.json_response(self.releases[f"{request.match_info['o']}/{request.match_info['r']}"])

        async def gl_list(request: web.Request) -> web.StreamResponse:
            self.api_calls += 1
            self.gl_project = request.match_info["project"]
            rel = self.releases["g/p"]
            return web.json_response([
                {"tag_name": "v9", "upcoming_release": True, "assets": {"links": []}},
                {"tag_name": rel["tag_name"], "name": rel["name"], "released_at": rel["published_at"],
                 "assets": {"links": [{"name": a["name"], "url": "https://ignored.example/x",
                                       "direct_asset_url": a["browser_download_url"]} for a in rel["assets"]],
                            "sources": [{"format": "zip", "url": "https://x/src.zip"}]}},
            ])

        async def dl(request: web.Request) -> web.StreamResponse:
            data = self.files.get(request.match_info["name"])
            if data is None:
                raise web.HTTPNotFound()
            return web.Response(body=data)

        app = web.Application()
        app.router.add_get("/repos/{o}/{r}/releases/latest", gh_latest)
        app.router.add_get("/api/v1/repos/{o}/{r}/releases/latest", fj_latest)
        app.router.add_get("/api/v4/projects/{project}/releases", gl_list)
        app.router.add_get("/dl/{name}", dl)
        return app


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.state = base / "state"
        self.home = base / "home"
        self.home.mkdir()
        self.proc = base / "proc"
        self.proc.mkdir()
        self.settings = SettingsStore(self.state)
        self.files = FileManager(roots=[FileRoot("home", "Home", self.home)], min_free_bytes=0)
        self.jobs = JobManager(self.state)
        self.dl = DownloadManager(self.files, self.jobs, self.settings, blocked=blocked, game_check=lambda: False)
        self.forge = FakeForge()
        self.srv = TestServer(self.forge.app(), host="127.0.0.1")
        await self.srv.start_server()
        self.forge.base = f"http://127.0.0.1:{self.srv.port}"
        self.gaming = False
        self.resolver = ReleaseResolver(blocked, github_api=self.forge.base)
        self.mgr = AppManager(self.files, self.jobs, self.dl, self.state, resolver=self.resolver,
                              proc_dir=str(self.proc), game_check=lambda: self.gaming)

    async def asyncTearDown(self) -> None:
        self.dl.shutdown_now()
        await self.jobs.shutdown(timeout=1.0)
        await self.srv.close()
        self._tmp.cleanup()

    async def run_job(self, job: dict) -> dict:
        await _wait_for(lambda: self.jobs.get(job["id"])["status"] in ("done", "error", "cancelled"))
        return self.jobs.get(job["id"])

    def staging_left(self) -> list[str]:
        return [str(p) for p in self.home.rglob(".pocketscope-*")]


class TestAppImageLifecycle(_Base):
    async def test_install_update_rollback(self) -> None:
        v1 = fake_elf(tail=b"version one")
        self.forge.add("o/r", "v1.0.0", {
            "Foo-1.0.0-x86_64.AppImage": v1,
            "Foo-1.0.0-aarch64.AppImage": fake_elf(machine=0xB7),
            "Foo-1.0.0-win64.zip": b"PK",
        })
        res = await self.mgr.resolve("https://github.com/o/r")
        self.assertEqual(res["recommended"], "Foo-1.0.0-x86_64.AppImage")
        self.assertEqual(res["skipped"], 2)
        self.assertEqual(res["release"]["tag"], "v1.0.0")

        calls: list = []
        with mock.patch("subprocess.Popen", side_effect=lambda *a, **k: calls.append(a)), \
             mock.patch("asyncio.create_subprocess_exec", side_effect=lambda *a, **k: calls.append(a)):
            job = await self.mgr.install("https://github.com/o/r", name="Foo")
            final = await self.run_job(job)
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(calls, [])  # the download is never run to check it
        self.assertEqual(final["meta"]["app_id"], "foo")
        self.assertEqual(final["meta"]["kind"], "appimage")
        self.assertEqual((final["meta"]["root"], final["meta"]["path"]), ("home", "AppImages/foo.AppImage"))
        path = self.home / "AppImages" / "foo.AppImage"
        self.assertEqual(path.read_bytes(), v1)
        self.assertTrue(os.stat(path).st_mode & stat.S_IXUSR)
        self.assertEqual(os.stat(self.state / "apps.json").st_mode & 0o777, 0o600)
        stored = json.loads((self.state / "apps.json").read_text())["apps"][0]
        self.assertEqual(stored["current_tag"], "v1.0.0")
        self.assertEqual(stored["repo"], "o/r")
        self.assertEqual(stored["source_type"], "github")
        self.assertEqual(self.staging_left(), [])

        # Check updates: nothing yet, then v1.1.0 (fresh, not from the cache).
        res = await self.mgr.check_updates("foo")
        self.assertEqual(res["results"][0]["status"], "up_to_date")
        v2 = fake_elf(tail=b"version two")
        self.forge.add("o/r", "v1.1.0", {"Foo-1.1.0-x86_64.AppImage": v2, "Foo-1.1.0-aarch64.AppImage": b"x"})
        res = await self.mgr.check_updates("foo")
        self.assertEqual(res["results"][0]["status"], "update")
        self.assertEqual(res["results"][0]["asset"], "Foo-1.1.0-x86_64.AppImage")

        job = await self.mgr.update("foo")
        final = await self.run_job(job)
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(final["meta"]["path"], "AppImages/foo.AppImage")  # same path: Steam keeps working
        self.assertEqual(path.read_bytes(), v2)
        self.assertEqual(path.with_name("foo.AppImage.prev").read_bytes(), v1)
        app = self.mgr.list()["apps"][0]
        self.assertEqual((app["current_tag"], app["prev_tag"], app["has_prev"]), ("v1.1.0", "v1.0.0", True))

        res = await self.mgr.rollback("foo")
        self.assertEqual(res["app"]["current_tag"], "v1.0.0")
        self.assertEqual(path.read_bytes(), v1)
        self.assertEqual(path.with_name("foo.AppImage.prev").read_bytes(), v2)
        await self.mgr.rollback("foo")  # rolling back twice rolls forward
        self.assertEqual(path.read_bytes(), v2)
        self.assertEqual(self.staging_left(), [])

    async def test_appimage_zipped_alone_installs_as_an_appimage(self) -> None:
        a1, a2 = fake_elf(tail=b"one"), fake_elf(tail=b"two")
        self.forge.add("o/sps", "v.0.21.0", {"shadps4-linux-sdl-0.21.0.zip": zip_bytes({"Shadps4-sdl.AppImage": a1})})
        final = await self.run_job(await self.mgr.install("https://github.com/o/sps", name="shadPS4"))
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(final["meta"]["kind"], "appimage")
        self.assertEqual(final["meta"]["path"], "AppImages/shadps4.AppImage")
        path = self.home / "AppImages/shadps4.AppImage"
        self.assertEqual(path.read_bytes(), a1)
        self.assertTrue(os.stat(path).st_mode & stat.S_IXUSR)
        self.forge.add("o/sps", "v.0.22.0", {
            "shadps4-linux-sdl-0.22.0.zip": zip_bytes({"Shadps4-sdl.AppImage": a2}),
            "shadps4-linux-qt-0.22.0.zip": zip_bytes({"Shadps4-qt.AppImage": a2}),
        })
        res = await self.mgr.check_updates("shadps4")
        self.assertEqual(res["results"][0]["asset"], "shadps4-linux-sdl-0.22.0.zip")
        final = await self.run_job(await self.mgr.update("shadps4"))
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(path.read_bytes(), a2)
        self.assertEqual(path.with_name("shadps4.AppImage.prev").read_bytes(), a1)
        self.assertEqual(self.staging_left(), [])
        # A zip with an AppImage *and* a folder is a port, not an AppImage.
        self.forge.add("o/mix", "v1", {"mix-linux.zip": zip_bytes({"Mix/Mix.AppImage": a1, "Mix/data/x": b"x"})})
        final = await self.run_job(await self.mgr.install("https://github.com/o/mix", name="Mix"))
        self.assertEqual(final["meta"]["kind"], "port")
        self.assertEqual(final["meta"]["exe"]["path"], "Games/Ports/Mix/Mix.AppImage")

    async def test_running_app_or_game_refuses_update_and_rollback(self) -> None:
        self.forge.add("o/r", "v1", {"Foo-1-x86_64.AppImage": fake_elf()})
        await self.run_job(await self.mgr.install("https://github.com/o/r", name="Foo"))
        path = self.home / "AppImages" / "foo.AppImage"
        path.with_name("foo.AppImage.prev").write_bytes(fake_elf())
        self.forge.add("o/r", "v2", {"Foo-2-x86_64.AppImage": fake_elf(tail=b"2")})
        (self.proc / "4242").mkdir()
        (self.proc / "4242" / "environ").write_bytes(b"APPIMAGE=" + str(path).encode() + b"\x00")
        for coro in (self.mgr.update("foo"), self.mgr.rollback("foo"), self.mgr.remove("foo")):
            with self.assertRaises(FileError) as cm:
                await coro
            self.assertEqual(cm.exception.status, 409)
            self.assertIn("running", cm.exception.message)
        self.assertTrue(self.mgr.list()["apps"][0]["running"])
        (self.proc / "4242" / "environ").unlink()
        self.gaming = True
        with self.assertRaises(FileError) as cm:
            await self.mgr.update("foo")
        self.assertIn("game", cm.exception.message)
        self.gaming = False
        job = await self.mgr.update("foo")
        with self.assertRaises(FileError) as cm:
            await self.mgr.update("foo")  # one update at a time
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual((await self.run_job(job))["status"], "done")

    async def test_bad_downloads_are_refused_and_cleaned(self) -> None:
        marker = self.home / "MARKER"
        self.forge.add("o/r", "v1", {
            "Evil-1-x86_64.AppImage": f"#!/bin/sh\ntouch {marker}\n".encode(),
        })
        final = await self.run_job(await self.mgr.install("https://github.com/o/r"))
        self.assertEqual(final["status"], "error")
        self.assertFalse(marker.exists())
        self.forge.add("o/plain", "v1", {"Plain-1-x86_64.AppImage": fake_elf(magic=b"\0\0\0", payload=b"none")})
        final = await self.run_job(await self.mgr.install("https://github.com/o/plain"))
        self.assertIn("Not an AppImage", final["error"])
        self.forge.add("o/dig", "v1", {"D-1-x86_64.AppImage": fake_elf()},
                       digests={"D-1-x86_64.AppImage": "sha256:" + "0" * 64})
        final = await self.run_job(await self.mgr.install("https://github.com/o/dig"))
        self.assertIn("SHA-256", final["error"])
        self.assertEqual(self.staging_left(), [])
        self.assertEqual(self.mgr.store.apps, {})
        self.assertEqual(list((self.home / "AppImages").iterdir()), [])
        self.forge.add("o/fp", "v1", {"App-x86_64.flatpak": b"x"})
        with self.assertRaises(FileError) as cm:
            await self.mgr.install("https://github.com/o/fp")
        self.assertIn("No Linux file", cm.exception.message)
        with self.assertRaises(FileError) as cm:
            await self.mgr.install("https://github.com/o/fp", asset_name="App-x86_64.flatpak")
        self.assertIn("Flatpak", cm.exception.message)

    async def test_gear_lever_appimages_are_read_only_until_adopted(self) -> None:
        apps = self.home / "AppImages"
        apps.mkdir()
        (apps / "eden.appimage").write_bytes(fake_elf())
        (apps / "eden.appimage.prev").write_bytes(fake_elf())
        (apps / "loose.AppImage").write_bytes(fake_elf())
        desk = self.home / ".local/share/applications"
        desk.mkdir(parents=True)
        (desk / "eden.desktop").write_text(
            f"[Desktop Entry]\nName=Eden\nTryExec={apps}/eden.appimage\nExec=env X=1 {apps}/eden.appimage %u\n"
            "X-AppImage-Version=v0.1\n"
        )
        (self.home / ".var/app/it.mijorus.gearlever").mkdir(parents=True)
        ext = {e["name"]: e for e in self.mgr.list()["external"]}
        self.assertEqual(set(ext), {"eden.appimage", "loose.AppImage"})
        self.assertEqual(ext["eden.appimage"]["managed_by"], "gearlever")
        self.assertEqual(ext["eden.appimage"]["version"], "v0.1")
        self.assertIsNone(ext["loose.AppImage"]["managed_by"])
        with self.assertRaises(FileError) as cm:
            await self.mgr.adopt("home", "AppImages/eden.appimage")
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(cm.exception.extra, {"managed_by": "gearlever"})
        res = await self.mgr.adopt("home", "AppImages/eden.appimage", force=True)
        self.assertEqual(res["app"]["source_type"], "none")
        self.assertFalse(res["app"]["can_update"])
        self.assertEqual({e["name"] for e in self.mgr.list()["external"]}, {"loose.AppImage"})
        with self.assertRaises(FileError):
            await self.mgr.adopt("home", "AppImages/eden.appimage", force=True)
        # A new install never takes a name another file uses, in any case.
        (apps / "foo.appimage").write_bytes(b"gear lever's")
        self.forge.add("o/foo", "v2", {"Foo-2-x86_64.AppImage": fake_elf()})
        final = await self.run_job(await self.mgr.install("https://github.com/o/foo", name="Foo"))
        self.assertEqual(final["meta"]["path"], "AppImages/foo-2.AppImage")
        self.assertEqual((apps / "foo.appimage").read_bytes(), b"gear lever's")

    async def test_remove_and_steam_appid(self) -> None:
        self.forge.add("o/r", "v1", {"Foo-1-x86_64.AppImage": fake_elf()})
        await self.run_job(await self.mgr.install("https://github.com/o/r", name="Foo"))
        res = self.mgr.set_steam_appid("foo", 3123456789)
        self.assertEqual(res["app"]["steam_appid"], 3123456789)
        for bad in ("x", -1, 2**32, True):
            with self.assertRaises(FileError):
                self.mgr.set_steam_appid("foo", bad)
        with self.assertRaises(FileError) as cm:
            self.mgr.set_steam_appid("../x", 1)
        self.assertEqual(cm.exception.status, 400)
        res = await self.mgr.remove("foo", delete_files=True)
        self.assertEqual(res["steam_appid"], 3123456789)
        self.assertFalse((self.home / "AppImages" / "foo.AppImage").exists())
        self.assertEqual(len(res["trashed"]), 1)  # to the Trash, not deleted
        self.assertEqual(self.mgr.list()["apps"], [])

    async def test_github_rate_limit_cache_redirect_guard_and_ca_bundle(self) -> None:
        with self.assertRaises(FileError) as cm:
            await self.mgr.resolve("https://github.com/o/limited")
        self.assertEqual(cm.exception.status, 429)
        self.assertIn("60", cm.exception.message)
        with self.assertRaises(FileError) as cm:
            await self.mgr.resolve("https://github.com/o/moved")
        self.assertEqual(cm.exception.status, 403)  # redirect to a blocked address
        with self.assertRaises(FileError) as cm:
            await self.mgr.resolve("https://github.com/o/none")
        self.assertEqual(cm.exception.status, 404)
        self.forge.add("o/r", "v1", {"Foo-1-x86_64.AppImage": fake_elf()})
        before = self.forge.api_calls
        await self.mgr.resolve("https://github.com/o/r")
        await self.mgr.resolve("https://github.com/o/r/releases")
        self.assertEqual(self.forge.api_calls, before + 1)  # second one from the cache
        ctx = ssl.create_default_context()
        with mock.patch.object(rel_mod, "tls_context", return_value=ctx) as tls:
            fresh = ReleaseResolver(blocked, github_api=self.forge.base)
            await fresh.resolve("https://github.com/o/r")
        tls.assert_called_once()
        self.assertIs(fresh._ssl, ctx)

    async def test_forgejo_and_gitlab_and_direct(self) -> None:
        self.forge.add("o/r", "1.0", {"Tool-1.0-linux-x86_64.tar.gz": b"x", "Tool-1.0-win.zip": b"x"})
        res = await self.mgr.resolve(f"{self.forge.base}/o/r/releases")
        self.assertEqual(res["source"]["type"], "forgejo")
        self.assertEqual([a["name"] for a in res["assets"]], ["Tool-1.0-linux-x86_64.tar.gz"])
        self.forge.add("g/p", "v3", {"P-3-x86_64.AppImage": b"x"})
        res = await self.mgr.resolve(f"{self.forge.base}/g/p/-/releases")
        self.assertEqual(res["source"]["type"], "gitlab")
        self.assertEqual(self.forge.gl_project, "g/p")
        self.assertEqual(res["release"]["tag"], "v3")  # the upcoming v9 is skipped
        self.assertEqual(res["assets"][0]["url"], f"{self.forge.base}/dl/P-3-x86_64.AppImage")
        # A direct link with no extension: the bytes decide.
        self.forge.files["blob"] = fake_elf()
        res = await self.mgr.resolve(f"{self.forge.base}/dl/blob")
        self.assertEqual(res["assets"][0]["kind"], "unknown")
        final = await self.run_job(await self.mgr.install(f"{self.forge.base}/dl/blob", name="Blob"))
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(final["meta"]["kind"], "appimage")
        self.assertEqual(self.mgr.store.apps["blob"]["source_type"], "direct")
        self.assertEqual((await self.mgr.check_updates("blob"))["results"][0]["status"], "no_source")


class TestPorts(_Base):
    async def test_port_install_update_keeps_user_data_and_rollback(self) -> None:
        elf = b"\x7fELF" + b"\0" * 5000
        v1 = tar_gz({
            "Game/game.x86_64": (elf, 0o755),
            "Game/data/level.bin": (b"level1", 0o644),
            "Game/config.ini": (b"vol=5", 0o644),
        })
        self.forge.add("o/port", "v1", {"Game-1.0-linux-x86_64.tar.gz": v1})
        final = await self.run_job(await self.mgr.install("https://github.com/o/port", name="My Port"))
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(final["meta"]["kind"], "port")
        self.assertEqual(final["meta"]["path"], "Games/Ports/My Port")
        self.assertEqual(final["meta"]["exe"], {"root": "home", "path": "Games/Ports/My Port/game.x86_64"})
        port = self.home / "Games/Ports/My Port"
        self.assertEqual((port / "data/level.bin").read_bytes(), b"level1")
        self.assertEqual(self.staging_left(), [])

        # The user plays: a save appears, the config changes.
        (port / "user").mkdir()
        (port / "user/save.dat").write_bytes(b"SAVE")
        (port / "config.ini").write_bytes(b"vol=9")
        os.utime(port / "config.ini", (1_800_000_000, 1_800_000_000))

        # v2 is a zip (no Unix modes) with a lone top folder.
        v2 = zip_bytes({
            "Game-2/game.x86_64": elf,
            "Game-2/data/level.bin": b"level2",
            "Game-2/config.ini": b"vol=5\nnew=1",
            "Game-2/new.txt": b"new",
        })
        self.forge.add("o/port", "v2", {"Game-2.0-linux-x86_64.zip": v2})
        res = await self.mgr.check_updates("my-port")
        self.assertEqual(res["results"][0]["asset"], "Game-2.0-linux-x86_64.zip")  # only archive candidate
        final = await self.run_job(await self.mgr.update("my-port"))
        self.assertEqual(final["status"], "done", final)
        self.assertIn("kept 2", final["detail"])
        self.assertEqual((port / "data/level.bin").read_bytes(), b"level2")
        self.assertEqual((port / "new.txt").read_bytes(), b"new")
        self.assertEqual((port / "user/save.dat").read_bytes(), b"SAVE")
        self.assertEqual((port / "config.ini").read_bytes(), b"vol=9")
        self.assertTrue(os.stat(port / "game.x86_64").st_mode & stat.S_IXUSR)  # +x restored after the zip
        prev = port.with_name("My Port.prev")
        self.assertEqual((prev / "data/level.bin").read_bytes(), b"level1")
        self.assertEqual(self.mgr.store.apps["my-port"]["exe"], str(port / "game.x86_64"))

        # A newer save after the update, then the next update keeps it too.
        (port / "user/save2.dat").write_bytes(b"S2")
        await self.mgr.rollback("my-port")
        self.assertEqual((port / "data/level.bin").read_bytes(), b"level1")
        self.assertEqual(self.mgr.store.apps["my-port"]["current_tag"], "v1")
        await self.mgr.rollback("my-port")
        self.assertEqual((port / "data/level.bin").read_bytes(), b"level2")
        self.assertEqual(self.staging_left(), [])

    async def test_adopted_port_updates_side_by_side(self) -> None:
        port = self.home / "Games/Ports/Old"
        port.mkdir(parents=True)
        (port / "run.sh").write_text("#!/bin/sh\n")
        (port / "save.dat").write_bytes(b"mine")
        with self.assertRaises(FileError) as cm:  # the link must lead to a release
            await self.mgr.adopt("home", "Games/Ports/Old", source_url="https://github.com/o/old")
        self.assertEqual(cm.exception.status, 404)
        self.forge.add("o/old", "v5", {"Old-5-linux-x86_64.tar.gz": tar_gz({"run.sh": (b"#!/bin/sh\necho 5\n", 0o755)})})
        res = await self.mgr.adopt("home", "Games/Ports/Old", name="Old", source_url="https://github.com/o/old")
        app_id = res["app"]["id"]
        self.assertTrue(res["app"]["can_update"])
        self.assertEqual((await self.mgr.check_updates(app_id))["results"][0]["status"], "unknown")
        final = await self.run_job(await self.mgr.update(app_id))
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(final["meta"]["mode"], "side_by_side")
        self.assertEqual(final["meta"]["path"], "Games/Ports/Old (v5)")
        self.assertEqual((port / "save.dat").read_bytes(), b"mine")  # old folder untouched
        self.assertEqual((port / "run.sh").read_text(), "#!/bin/sh\n")
        self.assertIn("echo 5", (self.home / "Games/Ports/Old (v5)/run.sh").read_text())
        self.assertEqual(self.mgr.store.apps[app_id]["current_tag"], "")


class TestRoutes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        (self.base / "root").mkdir()
        self.settings = SettingsStore(self.base / "settings")
        fm = FileManager(settings=self.settings, roots=[FileRoot(id="t", label="T", path=self.base / "root")])
        self.server = PocketScopeServer(self.settings, ROOT / "defaults" / "pwa", file_manager=fm)
        self.client = TestClient(TestServer(self.server.build_app()))
        await self.client.start_server()
        r = await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)
        self.assertEqual(r.status, 302)

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        await self.client.close()
        self._tmp.cleanup()

    async def test_routes_need_auth_and_same_origin(self) -> None:
        r = await self.client.get("/api/apps/list")
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual((await r.json())["apps"], [])
        app = self.base / "root" / "AppImages" / "x.AppImage"
        app.parent.mkdir()
        app.write_bytes(fake_elf())
        r = await self.client.post("/api/apps/adopt", json={"root": "t", "path": "AppImages/x.AppImage"},
                                   headers={"Origin": "http://evil.example"})
        self.assertEqual(r.status, 403)
        r = await self.client.post("/api/apps/adopt", json={"root": "t", "path": "AppImages/x.AppImage"})
        self.assertEqual(r.status, 200, await r.text())
        app_id = (await r.json())["app"]["id"]
        r = await self.client.post(f"/api/apps/{app_id}/steam-appid", json={"appid": 123})
        self.assertEqual((await r.json())["app"]["steam_appid"], 123)
        r = await self.client.post("/api/apps/nope/steam-appid", json={"appid": 1})
        self.assertEqual(r.status, 404)
        r = await self.client.post("/api/apps/resolve", json={"url": "http://localhost/x.AppImage"})
        self.assertEqual(r.status, 403)
        r = await self.client.post("/api/apps/update", json={"id": app_id})
        self.assertEqual(r.status, 400)  # adopted without a source
        r = await self.client.post("/api/apps/rollback", json={"id": app_id})
        self.assertEqual(r.status, 404)
        r = await self.client.post("/api/apps/remove", json={"id": app_id})
        self.assertEqual(r.status, 200)
        self.assertTrue(app.exists())  # files stay unless asked
        self.client.session.cookie_jar.clear()
        for method, path in (
            ("GET", "/api/apps/list"),
            ("POST", "/api/apps/resolve"),
            ("POST", "/api/apps/install"),
            ("POST", "/api/apps/check-updates"),
            ("POST", "/api/apps/update"),
            ("POST", "/api/apps/rollback"),
            ("POST", "/api/apps/adopt"),
            ("POST", "/api/apps/remove"),
            ("POST", f"/api/apps/{app_id}/steam-appid"),
        ):
            r = await self.client.request(method, path, json={})
            self.assertEqual(r.status, 401, path)


if __name__ == "__main__":
    unittest.main()
