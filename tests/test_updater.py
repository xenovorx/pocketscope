"""Unit and integration tests for PocketScope self-update checker."""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))

from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402
from pocketscope import updater as updater_mod  # noqa: E402
from pocketscope.updater import (  # noqa: E402
    MSG_BAD_HASH,
    MSG_NO_RELEASE,
    MSG_NO_SUMS,
    MSG_NO_ZIP,
    MSG_OFFLINE,
    MSG_TOO_BIG,
    UpdateChecker,
    is_newer_version,
    parse_sha256sums,
    parse_version,
)


class TestVersionAndChecksums(unittest.TestCase):
    def test_version_ordering(self) -> None:
        self.assertTrue(is_newer_version("v0.4.0", "0.3.0"))
        self.assertTrue(is_newer_version("0.10.0", "0.3.0"))
        self.assertTrue(is_newer_version("0.3.0", "0.3.0-dev.3"))
        self.assertTrue(is_newer_version("0.3.0-rc.2", "0.3.0-rc.1"))
        self.assertFalse(is_newer_version("v0.3.0", "0.3.0"))
        self.assertFalse(is_newer_version("0.2.9", "0.3.0"))
        self.assertFalse(is_newer_version("0.3.0-dev.9", "0.3.0"))
        self.assertGreater(parse_version("0.3.0"), parse_version("0.3.0-dev.3"))

    def test_parse_sha256sums(self) -> None:
        digest_a = "a" * 64
        digest_b = "B" * 64
        text = (
            f"# comment\n"
            f"{digest_a}  out/pocketscope-v0.4.0.zip\n"
            f"{digest_b} *pocketscope-v0.3.0.zip\n"
            f"badhash  pocketscope-v0.1.0.zip\n"
        )
        self.assertEqual(parse_sha256sums(text, "pocketscope-v0.4.0.zip"), digest_a)
        self.assertEqual(parse_sha256sums(text, "pocketscope-v0.3.0.zip"), digest_b.lower())
        self.assertEqual(parse_sha256sums(text, "pocketscope-v0.1.0.zip"), "")
        self.assertEqual(parse_sha256sums(text, "missing.zip"), "")


class TestUpdaterIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.mock_tag = "v0.4.0"
        self.mock_zip_bytes = b"PK\x03\x04demo"
        self.mock_sha = hashlib.sha256(self.mock_zip_bytes).hexdigest()
        self.serve_sums = True
        self.serve_asset = True
        self.sums_sha = self.mock_sha
        self.head_hits = 0

        async def handle_latest_probe(request: web.Request) -> web.StreamResponse:
            self.head_hits += 1
            if not self.mock_tag:
                return web.Response(status=404)
            return web.Response(
                status=302,
                headers={"Location": f"/xenovorx/pocketscope/releases/download/{self.mock_tag}/_"},
            )

        async def handle_asset(request: web.Request) -> web.StreamResponse:
            tag = request.match_info["tag"]
            name = request.match_info["name"]
            if tag != self.mock_tag:
                return web.Response(status=404)
            if name == f"pocketscope-{tag}.zip":
                if not self.serve_asset:
                    return web.Response(status=404)
                return web.Response(status=200, body=b"" if request.method == "HEAD" else self.mock_zip_bytes)
            if name == "SHA256SUMS":
                if not self.serve_sums:
                    return web.Response(status=404)
                return web.Response(status=200, text=f"{self.sums_sha}  pocketscope-{tag}.zip\n")
            return web.Response(status=404)

        mock_app = web.Application()
        mock_app.router.add_route("HEAD", "/xenovorx/pocketscope/releases/latest/download/_", handle_latest_probe)
        mock_app.router.add_route("*", "/xenovorx/pocketscope/releases/download/{tag}/{name}", handle_asset)
        self.gh_server = TestServer(mock_app)
        await self.gh_server.start_server()
        self.gh_base = str(self.gh_server.make_url("")).rstrip("/")

        self._tmp = tempfile.TemporaryDirectory()
        self.settings = SettingsStore(self._tmp.name)
        self.gaming = False
        self.checker = UpdateChecker(
            current_version="0.3.0",
            base_url=self.gh_base,
            allow_local=True,
            gaming_fn=lambda: self.gaming,
        )
        self.server = PocketScopeServer(
            self.settings,
            ROOT / "defaults" / "pwa",
            updater=self.checker,
            check_updates_on_start=False,
        )
        self.client = TestClient(TestServer(self.server.build_app()))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.server.close_all_clients()
        await self.client.close()
        await self.gh_server.close()
        self._tmp.cleanup()

    async def test_check_update_available_and_cache(self) -> None:
        res = await self.checker.check(force=False)
        self.assertTrue(res["checked_ok"])
        self.assertTrue(res["has_update"])
        self.assertEqual(res["latest_version"], "0.4.0")
        self.assertEqual(res["sha256"], self.mock_sha)
        self.assertEqual(res["asset_url"], f"{self.gh_base}/xenovorx/pocketscope/releases/download/v0.4.0/pocketscope-v0.4.0.zip")
        self.assertEqual(self.head_hits, 1)

        # Cached hit skips network probe while updating live gaming flag
        self.gaming = True
        cached = await self.checker.check(force=False)
        self.assertEqual(self.head_hits, 1)
        self.assertTrue(cached["gaming"])

        # force=True bypasses cache
        forced = await self.checker.check(force=True)
        self.assertEqual(self.head_hits, 2)
        self.assertTrue(forced["gaming"])

    async def test_up_to_date_and_missing_sums(self) -> None:
        self.mock_tag = "v0.3.0"
        self.serve_sums = False
        res = await self.checker.check(force=True)
        self.assertTrue(res["checked_ok"])
        self.assertFalse(res["has_update"])
        self.assertEqual(res["sha256"], "")

    async def test_missing_release_returns_clean_error(self) -> None:
        self.serve_asset = False
        res = await self.checker.check(force=True)
        self.assertFalse(res["checked_ok"])
        self.assertFalse(res["has_update"])
        self.assertEqual(res["error"], MSG_NO_ZIP)

    async def test_plain_errors(self) -> None:
        self.mock_tag = ""
        res = await self.checker.check(force=True)
        self.assertEqual(res["error"], MSG_NO_RELEASE)
        offline = UpdateChecker(current_version="0.3.0", base_url="http://127.0.0.1:9", allow_local=True)
        res = await offline.check(force=True)
        self.assertFalse(res["checked_ok"])
        self.assertEqual(res["error"], MSG_OFFLINE)

    async def test_notify_once_per_version(self) -> None:
        seen: list[str] = []

        async def on_update(status: dict) -> None:
            seen.append(status["latest_version"])

        self.checker.on_update = on_update
        await self.checker.check(force=True)
        await self.checker.check(force=True)
        self.assertEqual(seen, ["0.4.0"])
        self.mock_tag = "v0.5.0"
        await self.checker.check(force=True)
        self.assertEqual(seen, ["0.4.0", "0.5.0"])

    async def test_no_notify_when_up_to_date(self) -> None:
        seen: list[dict] = []
        self.checker.on_update = seen.append
        self.mock_tag = "v0.3.0"
        await self.checker.check(force=True)
        self.assertEqual(seen, [])

    async def test_prepare_install_good_zip(self) -> None:
        dest = Path(self._tmp.name) / "update"
        dest.mkdir()
        (dest / "pocketscope-v0.3.9.zip").write_bytes(b"old leftover")
        res = await self.checker.prepare_install(dest)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["sha256"], self.mock_sha)
        self.assertEqual(res["version"], "0.4.0")
        saved = Path(res["path"])
        self.assertEqual(saved.name, "pocketscope-v0.4.0.zip")
        self.assertEqual(hashlib.sha256(saved.read_bytes()).hexdigest(), self.mock_sha)
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["pocketscope-v0.4.0.zip"])
        UpdateChecker.clear_downloads(dest)
        self.assertEqual(list(dest.iterdir()), [])

    async def test_prepare_install_hash_mismatch_leaves_nothing(self) -> None:
        self.sums_sha = "0" * 64
        dest = Path(self._tmp.name) / "update"
        res = await self.checker.prepare_install(dest)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], MSG_BAD_HASH)
        self.assertEqual(list(dest.iterdir()), [])

    async def test_prepare_install_refuses_missing_sums(self) -> None:
        self.serve_sums = False
        dest = Path(self._tmp.name) / "update"
        res = await self.checker.prepare_install(dest)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], MSG_NO_SUMS)
        self.assertIn("/releases/tag/v0.4.0", res["release_url"])
        self.assertFalse(dest.exists() and any(dest.iterdir()))

    async def test_prepare_install_refuses_too_big(self) -> None:
        dest = Path(self._tmp.name) / "update"
        with mock.patch.object(updater_mod, "MAX_ASSET_BYTES", 4):
            res = await self.checker.prepare_install(dest)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], MSG_TOO_BIG)
        self.assertEqual(list(dest.iterdir()), [])

    async def test_prepare_install_refuses_while_gaming_or_up_to_date(self) -> None:
        dest = Path(self._tmp.name) / "update"
        self.gaming = True
        res = await self.checker.prepare_install(dest)
        self.assertFalse(res["ok"])
        self.assertIn("game", res["error"])
        self.gaming = False
        self.mock_tag = "v0.3.0"
        res = await self.checker.prepare_install(dest)
        self.assertFalse(res["ok"])
        self.assertIn("up to date", res["error"])

    async def test_check_updates_setting(self) -> None:
        self.assertTrue(self.settings.user_settings()["check_updates"])
        self.settings.update_user_settings({"check_updates": False})
        self.assertFalse(self.settings.user_settings()["check_updates"])
        with self.assertRaises(ValueError):
            self.settings.update_user_settings({"check_updates": "yes"})

    async def test_api_routes_auth_and_csrf(self) -> None:
        unauth_get = await self.client.get("/api/update")
        self.assertEqual(unauth_get.status, 401)
        unauth_post = await self.client.post("/api/update/check")
        self.assertEqual(unauth_post.status, 401)

        pair = await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)
        self.assertEqual(pair.status, 302)

        bad_origin = await self.client.post(
            "/api/update/check",
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(bad_origin.status, 403)

        r_check = await self.client.post("/api/update/check")
        self.assertEqual(r_check.status, 200)
        checked = await r_check.json()
        self.assertTrue(checked["has_update"])
        self.assertEqual(checked["sha256"], self.mock_sha)

        r_get = await self.client.get("/api/update")
        self.assertEqual(r_get.status, 200)
        got = await r_get.json()
        self.assertEqual(got["latest_version"], "0.4.0")


if __name__ == "__main__":
    unittest.main()
