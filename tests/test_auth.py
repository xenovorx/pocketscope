"""Unit and integration tests for PocketScope pairing, auth, and networking."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))

from pocketscope.auth import PinRateLimiter, SettingsStore  # noqa: E402
from pocketscope.net import classify_ipv4, list_interfaces  # noqa: E402
from pocketscope.server import SESSION_COOKIE, PocketScopeServer  # noqa: E402


class TestNetAndSettings(unittest.TestCase):
    def test_classify_ipv4(self) -> None:
        self.assertEqual(classify_ipv4("192.168.1.23"), "lan")
        self.assertEqual(classify_ipv4("10.0.0.5"), "lan")
        self.assertEqual(classify_ipv4("172.16.1.10"), "lan")
        self.assertEqual(classify_ipv4("100.64.0.1"), "tailscale")
        self.assertEqual(classify_ipv4("100.127.255.254"), "tailscale")
        self.assertEqual(classify_ipv4("8.8.8.8"), "other")
        self.assertEqual(classify_ipv4("not-an-ip"), "other")

    def test_list_interfaces_shape(self) -> None:
        ifaces = list_interfaces()
        self.assertIsInstance(ifaces, list)
        for item in ifaces:
            self.assertIn("ip", item)
            self.assertIn("iface", item)
            self.assertIn("kind", item)
            self.assertFalse(item["ip"].startswith("127."))

    def test_settings_permissions_0600(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SettingsStore(tmp)
            mode = stat.S_IMODE(os.stat(store.path).st_mode)
            self.assertEqual(mode, 0o600)
            self.assertEqual(store.port, 8795)
            self.assertGreaterEqual(len(store.token), 32)

    def test_rate_limiter_window(self) -> None:
        lim = PinRateLimiter(max_attempts=5, window_seconds=60.0)
        for i in range(5):
            ok, _ = lim.check("1.2.3.4", now=100.0 + i)
            self.assertTrue(ok)
            lim.record_failure("1.2.3.4", now=100.0 + i)
        ok, retry = lim.check("1.2.3.4", now=110.0)
        self.assertFalse(ok)
        self.assertGreaterEqual(retry, 1)
        ok_after, _ = lim.check("1.2.3.4", now=170.0)
        self.assertTrue(ok_after)


class TestServerAuth(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.settings = SettingsStore(self._tmp.name)
        self.server = PocketScopeServer(self.settings, ROOT / "defaults" / "pwa")
        self.client = TestClient(TestServer(self.server.build_app()))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.server.close_all_clients()
        await self.client.close()
        self._tmp.cleanup()

    async def test_unauthenticated_access(self) -> None:
        r_root = await self.client.get("/")
        self.assertEqual(r_root.status, 401)

        r_status = await self.client.get("/api/status")
        self.assertEqual(r_status.status, 401)

        r_static = await self.client.get("/static/app.js")
        self.assertEqual(r_static.status, 401)

        r_ws = await self.client.get("/ws")
        self.assertEqual(r_ws.status, 401)

        r_manifest = await self.client.get("/manifest.json")
        self.assertEqual(r_manifest.status, 200)

        r_icon = await self.client.get("/icon.svg")
        self.assertEqual(r_icon.status, 200)

    async def test_qr_pair_and_authenticated_routes(self) -> None:
        bad = await self.client.get("/pair?t=wrong", allow_redirects=False)
        self.assertEqual(bad.status, 403)

        good = await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)
        self.assertEqual(good.status, 302)
        self.assertEqual(good.headers["Location"], "/")
        cookie = good.cookies.get(SESSION_COOKIE)
        self.assertIsNotNone(cookie)
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertEqual(int(cookie["max-age"]), 30 * 24 * 3600)

        r_index = await self.client.get("/")
        self.assertEqual(r_index.status, 200)
        body = await r_index.text()
        self.assertIn("PocketScope", body)

        r_status = await self.client.get("/api/status")
        self.assertEqual(r_status.status, 200)
        data = await r_status.json()
        self.assertEqual(data["message"], "PocketScope ready")
        self.assertEqual(data["status"], "ready")

    async def test_rotate_invalidates_cookie_and_closes_ws(self) -> None:
        r_pair = await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)
        self.assertEqual(r_pair.status, 302)

        ws = await self.client.ws_connect("/ws")
        hello = await ws.receive_json()
        self.assertEqual(hello["type"], "hello")
        self.assertEqual(hello["clients"], 1)

        await self.server.rotate_token()

        closed_msg = await ws.receive()
        self.assertEqual(ws.close_code, 4001)
        self.assertTrue(closed_msg.type.name in {"CLOSE", "CLOSED"})

        r_after = await self.client.get("/api/status")
        self.assertEqual(r_after.status, 401)

    async def test_pin_flow_and_rate_limit(self) -> None:
        r_disabled = await self.client.post("/api/pair/pin", json={"pin": "1234"})
        self.assertEqual(r_disabled.status, 403)

        self.settings.set_pin(True, "2468")

        r_root = await self.client.get("/", allow_redirects=False)
        self.assertEqual(r_root.status, 302)
        self.assertEqual(r_root.headers["Location"], "/login")

        r_login = await self.client.get("/login")
        self.assertEqual(r_login.status, 200)

        for _ in range(5):
            wrong = await self.client.post("/api/pair/pin", json={"pin": "0000"})
            self.assertEqual(wrong.status, 401)

        locked = await self.client.post("/api/pair/pin", json={"pin": "2468"})
        self.assertEqual(locked.status, 429)
        self.assertIn("Retry-After", locked.headers)

        self.server.rate_limiter.reset("127.0.0.1")
        self.server.rate_limiter._failures.clear()
        ok = await self.client.post("/api/pair/pin", json={"pin": "2468"})
        self.assertEqual(ok.status, 200)

        status = await self.client.get("/api/status")
        self.assertEqual(status.status, 200)

    async def test_same_origin_and_logout(self) -> None:
        await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)

        evil = await self.client.post(
            "/api/auth/logout",
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(evil.status, 403)

        evil_fetch = await self.client.post(
            "/api/auth/logout",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(evil_fetch.status, 403)

        evil_ws = await self.client.get(
            "/ws",
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(evil_ws.status, 403)

        r_out = await self.client.post(
            "/api/auth/logout",
            headers={"Origin": f"http://127.0.0.1:{self.client.port}"},
        )
        self.assertEqual(r_out.status, 200)

        r_after = await self.client.get("/api/status")
        self.assertEqual(r_after.status, 401)


if __name__ == "__main__":
    unittest.main()
