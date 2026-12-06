"""Tests for Steam launch options validation, presets, CEF helpers, and HTTP routes."""

from __future__ import annotations

import json
import stat
import sys
import tempfile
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
from pocketscope.launch_options import (  # noqa: E402
    MAX_LAUNCH_OPTIONS_LEN,
    MAX_PRESET_LABEL_LEN,
    MAX_PRESET_VALUE_LEN,
    MAX_PRESETS,
    sanitize_presets,
    validate_launch_options,
    validate_preset_entry,
)
from pocketscope.server import PocketScopeServer  # noqa: E402
from pocketscope.steam_cef import SteamError  # noqa: E402
from test_steam_games import FakeProc, FakeSteam, SteamBase  # noqa: E402


class FakeLaunchSteam(FakeSteam):
    """Extends FakeSteam with regular Steam apps, tools, and launch options JS snippets."""

    def __init__(self, proc: FakeProc, steam_root: Path) -> None:
        super().__init__(proc, steam_root)
        self.apps: dict[int, dict[str, Any]] = {}

    def add_steam_app(
        self,
        appid: int,
        name: str,
        *,
        app_type: int = 1,
        installed: bool = True,
        launch_options: str = "",
        compat_tool: str = "",
        compat_tool_name: str = "",
        last_played: float = 0,
    ) -> None:
        self.apps[appid] = {
            "appid": appid,
            "name": name,
            "app_type": app_type,
            "is_shortcut": False,
            "installed": installed,
            "launch_options": launch_options,
            "compat_tool": compat_tool,
            "compat_tool_name": compat_tool_name,
            "last_played": last_played,
        }

    def _find_editable(self, appid: int) -> dict[str, Any] | None:
        if appid in self.shortcuts:
            s = self.shortcuts[appid]
            return {
                "appid": appid,
                "name": s["name"],
                "app_type": sg.SHORTCUT_APP_TYPE,
                "is_shortcut": True,
                "installed": True,
                "launch_options": s.get("launch_options") or "",
                "compat_tool": s.get("compat_tool") or "",
                "compat_tool_name": s.get("compat_tool_name") or "",
            }
        a = self.apps.get(appid)
        if a and a["app_type"] in (1, 2, sg.SHORTCUT_APP_TYPE):
            return dict(a)
        return None

    async def js(self, body: str, timeout: float = 10.0, **args: Any) -> Any:
        name = {getattr(sg, n): n for n in dir(sg) if n.startswith("_JS_")}[body]
        if name == "_JS_LIST_APPS":
            self.calls.append((name, args))
            out = [
                {
                    "appid": appid,
                    "name": s["name"],
                    "app_type": sg.SHORTCUT_APP_TYPE,
                    "is_shortcut": True,
                    "last_played": s.get("last_played", 0),
                }
                for appid, s in self.shortcuts.items()
            ]
            for appid, a in self.apps.items():
                if a["installed"] and a["app_type"] in (1, 2, sg.SHORTCUT_APP_TYPE):
                    out.append(
                        {
                            "appid": appid,
                            "name": a["name"],
                            "app_type": a["app_type"],
                            "is_shortcut": False,
                            "last_played": a.get("last_played", 0),
                        }
                    )
            return out
        if name == "_JS_GET_LAUNCH_OPTIONS":
            self.calls.append((name, args))
            entry = self._find_editable(args["appid"])
            if entry is None:
                raise SteamError(502, f"Steam: Error: App not found: {args['appid']}")
            return entry
        if name == "_JS_SET_LAUNCH_OPTIONS":
            self.calls.append((name, args))
            appid = args["appid"]
            val = args.get("launch_options") or ""
            if appid in self.shortcuts:
                self.shortcuts[appid]["launch_options"] = val
            elif appid in self.apps and self.apps[appid]["app_type"] in (1, 2, sg.SHORTCUT_APP_TYPE):
                self.apps[appid]["launch_options"] = val
            else:
                raise SteamError(502, f"Steam: Error: App not found: {appid}")
            entry = self._find_editable(appid)
            assert entry is not None
            return entry
        return await super().js(body, timeout=timeout, **args)


class TestLaunchValidation(unittest.TestCase):
    def test_validate_launch_options(self) -> None:
        self.assertEqual(validate_launch_options("  "), "")
        self.assertEqual(validate_launch_options('  WINEDLLOVERRIDES="winhttp=n,b" %command% -dx11  '), 'WINEDLLOVERRIDES="winhttp=n,b" %command% -dx11')
        self.assertEqual(validate_launch_options("-fullscreen -skipintro"), "-fullscreen -skipintro")
        self.assertEqual(validate_launch_options("./run_bepinex.sh %command%"), "./run_bepinex.sh %command%")
        with self.assertRaises(ValueError):
            validate_launch_options("", allow_empty=False)
        with self.assertRaises(ValueError):
            validate_launch_options("%command%")
        with self.assertRaises(ValueError):
            validate_launch_options("%command% -dx11")
        with self.assertRaises(ValueError):
            validate_launch_options("%command%\t-dx11")
        with self.assertRaises(ValueError):
            validate_launch_options("MANGOHUD=1\n%command%")
        with self.assertRaises(ValueError):
            validate_launch_options("a" * (MAX_LAUNCH_OPTIONS_LEN + 1))
        with self.assertRaises(ValueError):
            validate_launch_options(123)

    def test_validate_and_sanitize_presets(self) -> None:
        entry = validate_preset_entry("  BepInEx  ", 'WINEDLLOVERRIDES="winhttp=n,b" %command%')
        self.assertEqual(entry["label"], "BepInEx")
        self.assertRegex(entry["id"], r"^[A-Za-z0-9_-]{1,32}$")
        with self.assertRaises(ValueError):
            validate_preset_entry("", "MANGOHUD=1 %command%")
        with self.assertRaises(ValueError):
            validate_preset_entry("X" * (MAX_PRESET_LABEL_LEN + 1), "MANGOHUD=1 %command%")
        with self.assertRaises(ValueError):
            validate_preset_entry("Bad", "%command% -dx11")
        with self.assertRaises(ValueError):
            validate_preset_entry("Long", "x" * (MAX_PRESET_VALUE_LEN + 1))

        cleaned = sanitize_presets(
            [
                {"id": "ok1", "label": "MangoHud", "value": "mangohud %command%"},
                {"id": "ok1", "label": "Duplicate ID", "value": "gamemoderun %command%"},
                {"id": "bad id!", "label": "Bad ID", "value": "mangohud %command%"},
                {"id": "badval", "label": "Bare", "value": "%command% -dx11"},
                "not-a-dict",
            ]
        )
        self.assertEqual(len(cleaned), 1)
        self.assertEqual(cleaned[0]["id"], "ok1")


class TestSettingsPresets(unittest.TestCase):
    def test_preset_persistence_and_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "settings"
            store = SettingsStore(sdir)
            self.assertEqual(store.launch_presets(), [])
            presets = store.add_launch_preset("BepInEx", 'WINEDLLOVERRIDES="winhttp=n,b" %command%')
            self.assertEqual(len(presets), 1)
            pid = presets[0]["id"]
            mode = stat.S_IMODE(store.path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            reloaded = SettingsStore(sdir)
            self.assertEqual(reloaded.launch_presets(), presets)

            with self.assertRaises(KeyError):
                reloaded.delete_launch_preset("nonexistent")

            after = reloaded.delete_launch_preset(pid)
            self.assertEqual(after, [])
            self.assertEqual(SettingsStore(sdir).launch_presets(), [])

            for i in range(MAX_PRESETS):
                reloaded.add_launch_preset(f"P{i}", f"VAR_{i}=1 %command%")
            with self.assertRaises(ValueError):
                reloaded.add_launch_preset("Overflow", "VAR_X=1 %command%")

            # Corrupt entries in settings.json don't break loading.
            raw = json.loads(store.path.read_text(encoding="utf-8"))
            raw["launch_presets"].append({"id": "bad", "label": "Bad", "value": "%command% -x"})
            store.path.write_text(json.dumps(raw), encoding="utf-8")
            self.assertEqual(len(SettingsStore(sdir).launch_presets()), MAX_PRESETS)


class TestLaunchOptionsApi(SteamBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.fake = FakeLaunchSteam(self.proc, self.steam_root)
        self.games._js = self.fake.js  # type: ignore[method-assign]
        self.fake.add_existing(3000000101, "KameoRePowered", "/g/kameo")
        self.fake.shortcuts[3000000101]["last_played"] = 200
        self.fake.shortcuts[3000000101]["launch_options"] = 'LD_PRELOAD="" %command%'
        self.fake.add_steam_app(
            1030300,
            "Hollow Knight: Silksong",
            app_type=1,
            launch_options="./run_bepinex.sh %command%",
            compat_tool="steamlinuxruntime",
            compat_tool_name="Steam Linux Runtime 1.0",
            last_played=500,
        )
        self.fake.add_steam_app(
            367520,
            "Hollow Knight",
            app_type=1,
            launch_options="",
            compat_tool="proton_11",
            compat_tool_name="Proton 11.0-3",
            last_played=400,
        )
        self.fake.add_steam_app(1493710, "Proton Experimental", app_type=4, last_played=999)
        self.fake.add_steam_app(999999, "Uninstalled Game", app_type=1, installed=False, last_played=999)

        self.settings = SettingsStore(self.base / "cfg")
        self.server = PocketScopeServer(
            self.settings,
            ROOT / "defaults/pwa",
            file_manager=self.fm,
            jobs=self.jobs,
            steam=self.games,
        )
        app = self.server.build_app()
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        resp = await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)
        self.assertEqual(resp.status, 302)

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await super().asyncTearDown()

    async def test_list_apps_and_get_set_launch_options(self) -> None:
        r = await self.client.get("/api/steam/apps")
        self.assertEqual(r.status, 200)
        apps = (await r.json())["apps"]
        self.assertEqual([a["appid"] for a in apps], [1030300, 367520, 3000000101])
        self.assertFalse(apps[0]["is_shortcut"])
        self.assertTrue(apps[2]["is_shortcut"])

        # Read Steam game (Proton)
        g1 = await self.client.get("/api/steam/apps/367520/launch-options")
        self.assertEqual(g1.status, 200)
        d1 = (await g1.json())["app"]
        self.assertTrue(d1["is_proton"])
        self.assertFalse(d1["running"])
        self.assertEqual(d1["launch_options"], "")

        # Read Steam game (native Steam Linux Runtime)
        g2 = await self.client.get("/api/steam/apps/1030300/launch-options")
        self.assertEqual(g2.status, 200)
        d2 = (await g2.json())["app"]
        self.assertFalse(d2["is_proton"])
        self.assertEqual(d2["launch_options"], "./run_bepinex.sh %command%")

        # Update Steam game launch options
        self.proc.set_running(367520, True)
        p1 = await self.client.post(
            "/api/steam/apps/367520/launch-options",
            json={"launch_options": '  WINEDLLOVERRIDES="winhttp=n,b" %command%  '},
        )
        self.assertEqual(p1.status, 200)
        pd1 = (await p1.json())["app"]
        self.assertEqual(pd1["launch_options"], 'WINEDLLOVERRIDES="winhttp=n,b" %command%')
        self.assertTrue(pd1["running"])
        self.assertEqual(self.fake.apps[367520]["launch_options"], 'WINEDLLOVERRIDES="winhttp=n,b" %command%')

        # Update and then clear non-Steam shortcut launch options
        p2 = await self.client.post(
            "/api/steam/apps/3000000101/launch-options",
            json={"launch_options": "mangohud %command% -fullscreen"},
        )
        self.assertEqual(p2.status, 200)
        self.assertEqual(self.fake.shortcuts[3000000101]["launch_options"], "mangohud %command% -fullscreen")

        p3 = await self.client.post("/api/steam/apps/3000000101/launch-options", json={"launch_options": "   "})
        self.assertEqual(p3.status, 200)
        self.assertEqual(self.fake.shortcuts[3000000101]["launch_options"], "")

    async def test_launch_options_validation_and_conflicts(self) -> None:
        # Bare %command% rejected
        bad = await self.client.post(
            "/api/steam/apps/367520/launch-options",
            json={"launch_options": "%command% -dx11"},
        )
        self.assertEqual(bad.status, 400)

        # Missing / non-string rejected
        bad2 = await self.client.post("/api/steam/apps/367520/launch-options", json={"launch_options": 42})
        self.assertEqual(bad2.status, 400)

        # Tool (app_type=4) or unknown appid -> 404
        tool = await self.client.get("/api/steam/apps/1493710/launch-options")
        self.assertEqual(tool.status, 404)
        missing = await self.client.post("/api/steam/apps/777777/launch-options", json={"launch_options": ""})
        self.assertEqual(missing.status, 404)

        # Active installer job owning shortcut -> 409
        self.jobs.create("steam_install", "Installing", meta={"appid": 3000000101, "stage": "installing"})
        busy = await self.client.post(
            "/api/steam/apps/3000000101/launch-options",
            json={"launch_options": "mangohud %command%"},
        )
        self.assertEqual(busy.status, 409)

    async def test_presets_http_routes(self) -> None:
        r0 = await self.client.get("/api/launch-options/presets")
        self.assertEqual(r0.status, 200)
        self.assertEqual((await r0.json())["presets"], [])

        r1 = await self.client.post(
            "/api/launch-options/presets",
            json={"label": "BepInEx", "value": 'WINEDLLOVERRIDES="winhttp=n,b" %command%'},
        )
        self.assertEqual(r1.status, 200)
        presets = (await r1.json())["presets"]
        self.assertEqual(len(presets), 1)
        pid = presets[0]["id"]

        bad = await self.client.post(
            "/api/launch-options/presets",
            json={"label": "Bad", "value": "%command% -dx11"},
        )
        self.assertEqual(bad.status, 400)

        d1 = await self.client.delete(f"/api/launch-options/presets/{pid}")
        self.assertEqual(d1.status, 200)
        self.assertEqual((await d1.json())["presets"], [])

        d2 = await self.client.delete("/api/launch-options/presets/missing")
        self.assertEqual(d2.status, 404)
