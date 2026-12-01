"""Tests for remote input (uinput keyboard/pointer) and the clipboard bridge."""

from __future__ import annotations

import asyncio
import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))

from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.clipboard import ClipboardBridge, ClipboardError, read_session_env  # noqa: E402
from pocketscope.files import FileManager, FileRoot  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402
from pocketscope.uinput_hid import (  # noqa: E402
    BTN_LEFT,
    BTN_RIGHT,
    EV_KEY,
    EV_REL,
    EV_SYN,
    INPUT_EVENT,
    KEY,
    REL_WHEEL,
    REL_X,
    REL_Y,
    UI_DEV_CREATE,
    UI_DEV_DESTROY,
    UI_DEV_SETUP,
    UI_SET_EVBIT,
    UI_SET_KEYBIT,
    UINPUT_SETUP,
    InputError,
    UInputDevice,
    VirtualInput,
    char_to_key,
    parse_combo,
)

SHIFT = KEY["LEFTSHIFT"]
CTRL = KEY["LEFTCTRL"]
ALT = KEY["LEFTALT"]


class FakeUInput:
    """Records ioctls and decodes written input_event structs."""

    def __init__(self, open_error: Exception | None = None) -> None:
        self.open_error = open_error
        self.ioctls: list[tuple[int, object]] = []
        self.frames: list[list[tuple[int, int, int]]] = []
        self.closed = 0
        self.opened = 0

    def open(self, path: str, flags: int) -> int:
        if self.open_error:
            raise self.open_error
        self.opened += 1
        return 42

    def ioctl(self, fd: int, req: int, arg: object = 0) -> int:
        self.ioctls.append((req, arg))
        return 0

    def write(self, fd: int, data: bytes) -> int:
        size = INPUT_EVENT.size
        self.assert_aligned(data)
        events = [INPUT_EVENT.unpack(data[i : i + size])[2:] for i in range(0, len(data), size)]
        self.frames.append(events)
        return len(data)

    @staticmethod
    def assert_aligned(data: bytes) -> None:
        assert len(data) % INPUT_EVENT.size == 0

    def close(self, fd: int) -> None:
        self.closed += 1

    def device(self) -> UInputDevice:
        return UInputDevice(path="/dev/null", opener=self.open, ioctl=self.ioctl, writer=self.write, closer=self.close)

    def key_events(self) -> list[tuple[int, int]]:
        """(code, value) of every EV_KEY in order."""
        return [(c, v) for frame in self.frames for (t, c, v) in frame if t == EV_KEY]


def fast_input(fake: FakeUInput, **kw) -> VirtualInput:
    kw.setdefault("settle_delay", 0)
    kw.setdefault("key_delay", 0)
    return VirtualInput(device=fake.device(), **kw)


class TestKeymap(unittest.TestCase):
    def test_char_mapping(self) -> None:
        self.assertEqual(char_to_key("a"), (KEY["A"], False))
        self.assertEqual(char_to_key("A"), (KEY["A"], True))
        self.assertEqual(char_to_key("!"), (KEY["1"], True))
        self.assertEqual(char_to_key("?"), (KEY["SLASH"], True))
        self.assertEqual(char_to_key("/"), (KEY["SLASH"], False))
        self.assertEqual(char_to_key("\n"), (KEY["ENTER"], False))
        self.assertEqual(char_to_key(" "), (KEY["SPACE"], False))
        self.assertIsNone(char_to_key("é"))
        self.assertIsNone(char_to_key("😀"))

    def test_combo_parsing(self) -> None:
        c = parse_combo("Ctrl+Shift+Esc")
        self.assertEqual(c.modifiers, (CTRL, SHIFT))
        self.assertEqual(c.key, KEY["ESC"])
        self.assertEqual(parse_combo("alt+f4").key, KEY["F4"])
        self.assertEqual(parse_combo("Escape").key, KEY["ESC"])
        self.assertEqual(parse_combo("Ctrl+V").key, KEY["V"])
        self.assertEqual(parse_combo("Ctrl++").key, KEY["EQUAL"])
        self.assertEqual(parse_combo("Ctrl++").modifiers, (CTRL, SHIFT))
        self.assertEqual(parse_combo("?").modifiers, (SHIFT,))
        for bad in ("", "Hyper+A", "Ctrl+", "Ctrl+Nope", "x" * 80):
            with self.assertRaises(InputError):
                parse_combo(bad)


class TestUInputDevice(unittest.IsolatedAsyncioTestCase):
    async def test_setup_sequence_and_destroy(self) -> None:
        fake = FakeUInput()
        dev = fake.device()
        dev.create()
        reqs = [r for r, _ in fake.ioctls]
        self.assertEqual(UINPUT_SETUP.size, 92)
        self.assertIn((UI_SET_EVBIT, EV_KEY), fake.ioctls)
        self.assertIn((UI_SET_EVBIT, EV_REL), fake.ioctls)
        self.assertIn((UI_SET_KEYBIT, BTN_LEFT), fake.ioctls)
        setup = [a for r, a in fake.ioctls if r == UI_DEV_SETUP][0]
        self.assertEqual(len(setup), 92)
        self.assertIn(b"PocketScope Virtual Input", setup)
        self.assertLess(reqs.index(UI_DEV_SETUP), reqs.index(UI_DEV_CREATE))
        self.assertEqual(reqs[-1], UI_DEV_CREATE)
        dev.create()  # idempotent
        self.assertEqual(fake.opened, 1)
        dev.destroy()
        self.assertEqual(fake.ioctls[-1][0], UI_DEV_DESTROY)
        self.assertEqual(fake.closed, 1)
        self.assertFalse(dev.is_open)

    async def test_ioctl_numbers_match_kernel_headers(self) -> None:
        self.assertEqual(UI_DEV_CREATE, 0x5501)
        self.assertEqual(UI_DEV_DESTROY, 0x5502)
        self.assertEqual(UI_DEV_SETUP, 0x405C5503)
        self.assertEqual(UI_SET_EVBIT, 0x40045564)
        self.assertEqual(UI_SET_KEYBIT, 0x40045565)
        self.assertEqual(INPUT_EVENT.size, 24)

    async def test_permission_error_is_clear(self) -> None:
        vi = fast_input(FakeUInput(open_error=PermissionError(13, "denied")))
        with self.assertRaises(InputError) as ctx:
            await vi.press_combo("Enter")
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("/dev/null", ctx.exception.message)
        self.assertIn("No write access", vi.last_error)

    async def test_type_text_with_shift(self) -> None:
        fake = FakeUInput()
        vi = fast_input(fake)
        res = await vi.type_text("Hi!é", enter=True)
        self.assertEqual(res, {"ok": True, "typed": 3, "skipped": 1, "cancelled": False})
        self.assertEqual(
            fake.key_events(),
            [
                (SHIFT, 1), (KEY["H"], 1), (KEY["H"], 0), (SHIFT, 0),
                (KEY["I"], 1), (KEY["I"], 0),
                (SHIFT, 1), (KEY["1"], 1), (KEY["1"], 0), (SHIFT, 0),
                (KEY["ENTER"], 1), (KEY["ENTER"], 0),
            ],
        )
        # Every frame ends with a SYN_REPORT.
        self.assertTrue(all(frame[-1][0] == EV_SYN for frame in fake.frames))
        await vi.close()

    async def test_combo_releases_in_reverse(self) -> None:
        fake = FakeUInput()
        vi = fast_input(fake)
        await vi.press_combo("Alt+F4")
        self.assertEqual(fake.key_events(), [(ALT, 1), (KEY["F4"], 1), (KEY["F4"], 0), (ALT, 0)])
        await vi.close()

    async def test_length_and_empty_bounds(self) -> None:
        vi = fast_input(FakeUInput(), max_text=10)
        with self.assertRaises(InputError) as ctx:
            await vi.type_text("x" * 11)
        self.assertEqual(ctx.exception.status, 413)
        with self.assertRaises(InputError) as ctx:
            await vi.type_text("ñ")
        self.assertEqual(ctx.exception.status, 400)

    async def test_busy_and_cancel(self) -> None:
        fake = FakeUInput()
        vi = fast_input(fake, key_delay=0.01)
        task = asyncio.create_task(vi.type_text("a" * 200))
        await asyncio.sleep(0.05)
        with self.assertRaises(InputError) as ctx:
            await vi.type_text("b")
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(InputError):
            await vi.press_combo("Esc")
        self.assertTrue(vi.cancel_typing())
        res = await task
        self.assertTrue(res["cancelled"])
        self.assertLess(res["typed"], 200)
        # Nothing left pressed.
        downs = sum(1 for _, v in fake.key_events() if v == 1)
        ups = sum(1 for _, v in fake.key_events() if v == 0)
        self.assertEqual(downs, ups)
        await vi.close()

    async def test_pointer_scroll_buttons(self) -> None:
        fake = FakeUInput()
        vi = fast_input(fake)
        await vi.move(3.6, -2.2)
        await vi.move(0.6, 0.3)  # fractional remainders accumulate
        await vi.move(99999, 0)  # clamped
        await vi.scroll(dy=-3)
        await vi.button("left", True)
        await vi.button("left", True)  # duplicate down ignored
        await vi.click("right")
        self.assertEqual(fake.frames[0][:2], [(EV_REL, REL_X, 3), (EV_REL, REL_Y, -2)])
        self.assertEqual(fake.frames[1][:-1], [(EV_REL, REL_X, 1)])  # 0.6+0.6 -> 1, -0.2+0.3 -> 0
        self.assertEqual(fake.frames[2][0], (EV_REL, REL_X, 2000))
        self.assertEqual(fake.frames[3][0], (EV_REL, REL_WHEEL, -3))
        self.assertEqual(fake.key_events(), [(BTN_LEFT, 1), (BTN_RIGHT, 1), (BTN_RIGHT, 0)])
        with self.assertRaises(InputError):
            await vi.button("thumb", True)
        await vi.close()  # releases the held left button before destroying
        self.assertEqual(fake.key_events()[-1], (BTN_LEFT, 0))
        self.assertEqual(fake.ioctls[-1][0], UI_DEV_DESTROY)

    async def test_lazy_create_and_idle_destroy(self) -> None:
        fake = FakeUInput()
        vi = fast_input(fake, idle_timeout=0.1)
        self.assertEqual(fake.opened, 0)  # nothing created up front
        self.assertFalse(vi.status()["device_active"])
        await vi.press_combo("Enter")
        self.assertTrue(vi.device.is_open)
        for _ in range(40):
            await asyncio.sleep(0.025)
            if not vi.device.is_open:
                break
        self.assertFalse(vi.device.is_open)
        self.assertEqual(fake.ioctls[-1][0], UI_DEV_DESTROY)
        await vi.press_combo("Enter")  # recreated on demand
        self.assertEqual(fake.opened, 2)
        await vi.close()


class FakeCef:
    """Minimal Chrome DevTools endpoint: /json + one page WebSocket."""

    def __init__(self, title: str = "Steam Big Picture Mode", result: object = True) -> None:
        self.title = title
        self.result = result
        self.expressions: list[str] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/json", self.handle_json)
        app.router.add_get("/devtools/page/{id}", self.handle_ws)
        return app

    async def handle_json(self, request: web.Request) -> web.Response:
        base = f"ws://{request.host}/devtools/page"
        return web.json_response(
            [
                {"type": "page", "title": "SharedJSContext", "webSocketDebuggerUrl": f"{base}/shared"},
                {"type": "page", "title": self.title, "webSocketDebuggerUrl": f"{base}/bpm"},
            ]
        )

    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            data = json.loads(msg.data)
            self.expressions.append(request.match_info["id"] + ":" + data["params"]["expression"])
            await ws.send_json({"id": 99, "method": "Runtime.consoleAPICalled", "params": {}})
            await ws.send_json({"id": data["id"], "result": {"result": {"type": "boolean", "value": self.result}}})
        return ws


class TestClipboardBridge(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.bin = self.base / "bin"
        self.bin.mkdir()

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def _cef(self, cef: FakeCef) -> TestServer:
        server = TestServer(cef.app())
        await server.start_server()
        self.addAsyncCleanup(server.close)
        return server

    async def test_cef_big_picture_tab(self) -> None:
        cef = FakeCef()
        srv = await self._cef(cef)
        bridge = ClipboardBridge(cef_url=str(srv.make_url("")), search_path=str(self.bin))
        text = 'héllo "world" </script>\n😀'
        res = await bridge.set_text(text)
        self.assertEqual(res, {"ok": True, "method": "steam-cef"})
        self.assertEqual(len(cef.expressions), 1)
        target, expr = cef.expressions[0].split(":", 1)
        self.assertEqual(target, "bpm")  # never SharedJSContext
        self.assertIn(json.dumps(text), expr)
        self.assertIn("execCommand('copy')", expr)

    def _fake_xclip(self) -> Path:
        out = self.base / "xclip-out.txt"
        script = self.bin / "xclip"
        script.write_text(f'#!/bin/sh\necho "$DISPLAY $*" > "{out}.args"\ncat > "{out}"\n', encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        return out

    async def test_cli_fallback_when_no_steam(self) -> None:
        out = self._fake_xclip()
        env_file = self.base / "gamescope-environment"
        env_file.write_text("DISPLAY=:0\nGAMESCOPE_WAYLAND_DISPLAY=gamescope-0\n", encoding="utf-8")
        bridge = ClipboardBridge(cef_url="http://127.0.0.1:9", search_path=str(self.bin), env_file=env_file)
        res = await bridge.set_text("fallback text")
        self.assertEqual(res["method"], "xclip")
        self.assertEqual(out.read_text(encoding="utf-8"), "fallback text")
        self.assertEqual(Path(f"{out}.args").read_text(encoding="utf-8").strip(), ":0 -selection clipboard -in")

    async def test_copy_false_falls_through_and_errors(self) -> None:
        cef = FakeCef(result=False)
        srv = await self._cef(cef)
        bridge = ClipboardBridge(cef_url=str(srv.make_url("")), search_path=str(self.bin))
        with self.assertRaises(ClipboardError) as ctx:
            await bridge.set_text("x")
        self.assertEqual(ctx.exception.status, 503)
        self.assertIn("copy returned false", ctx.exception.message)

    async def test_missing_tab_and_bounds(self) -> None:
        cef = FakeCef(title="Something else")
        srv = await self._cef(cef)
        bridge = ClipboardBridge(cef_url=str(srv.make_url("")), search_path=str(self.bin))
        with self.assertRaises(ClipboardError) as ctx:
            await bridge.set_text("x")
        self.assertIn("Big Picture tab not found", ctx.exception.message)
        with self.assertRaises(ClipboardError) as ctx:
            await bridge.set_text("")
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(ClipboardError) as ctx:
            await bridge.set_text("x" * (64 * 1024 + 1))
        self.assertEqual(ctx.exception.status, 413)

    def test_session_env(self) -> None:
        env_file = self.base / "env"
        env_file.write_text("DISPLAY=:0\nGAMESCOPE_WAYLAND_DISPLAY=gamescope-0\nSHELL=/bin/fish\n", encoding="utf-8")
        env = read_session_env(uid=1000, env_file=env_file)
        self.assertEqual(env["DISPLAY"], ":0")
        self.assertEqual(env["WAYLAND_DISPLAY"], "gamescope-0")
        self.assertEqual(env["XDG_RUNTIME_DIR"], "/run/user/1000")
        self.assertNotIn("SHELL", env)


class TestInputRoutes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        (self.base / "root").mkdir()
        self.fake = FakeUInput()
        self.cef = FakeCef()
        self.cef_server = TestServer(self.cef.app())
        await self.cef_server.start_server()
        self.settings = SettingsStore(self.base / "settings")
        fm = FileManager(settings=self.settings, roots=[FileRoot(id="t", label="T", path=self.base / "root")])
        self.server = PocketScopeServer(
            self.settings,
            ROOT / "defaults" / "pwa",
            file_manager=fm,
            virtual_input=fast_input(self.fake, max_text=50),
            clipboard=ClipboardBridge(cef_url=str(self.cef_server.make_url("")), search_path=str(self.base)),
        )
        self.client = TestClient(TestServer(self.server.build_app()))
        await self.client.start_server()
        r = await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)
        self.assertEqual(r.status, 302)

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        await self.client.close()
        await self.cef_server.close()
        self._tmp.cleanup()

    async def test_auth_and_origin_required(self) -> None:
        r = await self.client.post("/api/input/key", json={"key": "Enter"}, headers={"Origin": "http://evil.example"})
        self.assertEqual(r.status, 403)
        self.client.session.cookie_jar.clear()
        for path in ("/api/input/text", "/api/input/key", "/api/input/clipboard"):
            r = await self.client.post(path, json={"text": "x", "key": "Enter"})
            self.assertEqual(r.status, 401, path)
        self.assertEqual(self.fake.opened, 0)

    async def test_type_key_and_bounds(self) -> None:
        r = await self.client.post("/api/input/text", json={"text": "ok", "enter": True})
        self.assertEqual(r.status, 200)
        self.assertEqual((await r.json())["typed"], 2)
        r = await self.client.post("/api/input/key", json={"key": "Alt+Enter"})
        self.assertEqual(r.status, 200)
        r = await self.client.post("/api/input/key", json={"key": "Bogus+Key"})
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/input/text", json={"text": "x" * 51})
        self.assertEqual(r.status, 413)
        r = await self.client.post("/api/input/text", json={"text": 5})
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/input/text", data="not json", headers={"Content-Type": "application/json"})
        self.assertEqual(r.status, 400)
        r = await self.client.get("/api/input/status")
        st = await r.json()
        self.assertTrue(st["device_active"])
        self.assertIn("clipboard_tools", st)

    async def test_clipboard_copy_and_paste(self) -> None:
        r = await self.client.post("/api/input/clipboard", json={"text": "¡hola!"})
        self.assertEqual(r.status, 200)
        self.assertEqual(await r.json(), {"ok": True, "method": "steam-cef", "pasted": False})
        self.assertEqual(self.fake.key_events(), [])
        r = await self.client.post("/api/input/clipboard", json={"text": "¡hola!", "paste": True})
        self.assertTrue((await r.json())["pasted"])
        self.assertEqual(self.fake.key_events(), [(CTRL, 1), (KEY["V"], 1), (KEY["V"], 0), (CTRL, 0)])

    async def test_ws_pointer_and_held_button_release(self) -> None:
        ws = await self.client.ws_connect("/ws")
        hello = await ws.receive_json()
        self.assertEqual(hello["type"], "hello")
        await ws.send_json({"type": "pointer", "dx": 5, "dy": -4})
        await ws.send_json({"type": "pointer", "dx": "evil", "dy": 1})
        await ws.send_json({"type": "scroll", "dy": 2})
        await ws.send_json({"type": "click", "button": "left"})
        await ws.send_json({"type": "button", "button": "left", "down": True})
        await ws.send_json({"type": "click", "button": "laser"})
        err = await asyncio.wait_for(ws.receive_json(), timeout=2)
        self.assertEqual(err["type"], "input_error")
        await ws.close()
        for _ in range(40):
            if self.fake.key_events() and self.fake.key_events()[-1] == (BTN_LEFT, 0):
                break
            await asyncio.sleep(0.025)
        rels = [(c, v) for frame in self.fake.frames for (t, c, v) in frame if t == EV_REL]
        self.assertEqual(rels[:2], [(REL_X, 5), (REL_Y, -4)])
        self.assertIn((REL_Y, 1), rels)
        self.assertIn((REL_WHEEL, 2), rels)
        keys = self.fake.key_events()
        self.assertEqual(keys[:3], [(BTN_LEFT, 1), (BTN_LEFT, 0), (BTN_LEFT, 1)])
        self.assertEqual(keys[-1], (BTN_LEFT, 0))  # released when the phone disconnected


if __name__ == "__main__":
    unittest.main()
