"""Tests for zero-overhead telemetry: parsers, fixture sysfs trees, and hub lifecycle."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "py_modules"))

from pocketscope.auth import SettingsStore  # noqa: E402
from pocketscope.files import FileManager, FileRoot  # noqa: E402
from pocketscope.server import PocketScopeServer  # noqa: E402
from pocketscope.telemetry import (  # noqa: E402
    CpuSampler,
    FanWatch,
    TelemetryCollector,
    TelemetryHub,
    parse_meminfo,
    parse_nvidia_smi,
    parse_proc_stat,
)

STAT_1 = """cpu  100 0 100 800 0 0 0 0 0 0
cpu0 50 0 50 400 0 0 0 0 0 0
cpu1 50 0 50 400 0 0 0 0 0 0
intr 12345
"""
STAT_2 = """cpu  200 0 200 1000 0 0 0 0 0 0
cpu0 150 0 50 400 0 0 0 0 0 0
cpu1 50 0 150 600 0 0 0 0 0 0
"""
MEMINFO = """MemTotal:       32521752 kB
MemFree:         1000000 kB
MemAvailable:   27792316 kB
SwapTotal:      32521212 kB
SwapFree:       32495096 kB
"""


def _w(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")


def _hwmon(sys_root: Path, idx: int, name: str, device: Path, files: dict[str, str]) -> Path:
    chip = sys_root / "class" / "hwmon" / f"hwmon{idx}"
    chip.mkdir(parents=True)
    device.mkdir(parents=True, exist_ok=True)
    (chip / "device").symlink_to(device)
    _w(chip / "name", name)
    for fname, val in files.items():
        _w(chip / fname, val)
    return chip


def build_nvidia_desktop(base: Path) -> tuple[Path, Path]:
    """Intel + NVIDIA desktop: coretemp, nct6798 with empty headers, 3x nvme, NVIDIA card, no battery."""
    proc = base / "proc"
    sysr = base / "sys"
    _w(proc / "stat", STAT_1)
    _w(proc / "meminfo", MEMINFO)
    _w(proc / "loadavg", "0.91 0.81 0.73 1/954 82332")
    devs = sysr / "devices"
    _hwmon(sysr, 0, "acpitz", devs / "virtual" / "thermal_zone0", {"temp1_input": "27800"})
    _hwmon(sysr, 1, "nvme", devs / "pci" / "nvme" / "nvme2", {"temp1_input": "39850", "temp1_label": "Composite", "temp3_input": "69850"})
    _hwmon(sysr, 2, "nvme", devs / "pci" / "nvme" / "nvme1", {"temp1_input": "50850", "temp1_label": "Composite"})
    _hwmon(
        sysr,
        4,
        "nct6798",
        devs / "platform" / "nct6775.656",
        {
            "temp1_input": "38000",
            "temp1_label": "SYSTIN",
            "temp9_input": "0",
            "fan1_input": "754",
            "fan2_input": "1127",
            "fan3_input": "0",
            "fan6_input": "0",
            "pwm6": "255",
            "pwm6_enable": "5",
        },
    )
    _hwmon(
        sysr,
        7,
        "coretemp",
        devs / "platform" / "coretemp.0",
        {
            "temp1_input": "38000",
            "temp1_label": "Package id 0",
            "temp2_input": "35000",
            "temp2_label": "Core 0",
        },
    )
    _w(sysr / "class" / "drm" / "card1" / "device" / "vendor", "0x10de")
    (sysr / "class" / "power_supply").mkdir(parents=True)
    for n in (0, 1):
        _w(sysr / "devices" / "system" / "cpu" / f"cpu{n}" / "cpufreq" / "scaling_cur_freq", str(4800000 + n * 100000))
    return proc, sysr


def build_amd_handheld(base: Path) -> tuple[Path, Path]:
    """Steam Deck-like: amdgpu APU (no k10temp), jupiter fan, BAT1 + a controller battery."""
    proc = base / "proc"
    sysr = base / "sys"
    _w(proc / "stat", STAT_1)
    _w(proc / "meminfo", MEMINFO)
    _w(proc / "loadavg", "1.50 1.00 0.50 1/300 1234")
    gpu_dev = sysr / "devices" / "pci" / "0000:04:00.0"
    _w(gpu_dev / "vendor", "0x1002")
    _w(gpu_dev / "gpu_busy_percent", "57")
    _w(gpu_dev / "mem_info_vram_used", str(800 * 1024 * 1024))
    _w(gpu_dev / "mem_info_vram_total", str(1024 * 1024 * 1024))
    card = sysr / "class" / "drm" / "card0"
    card.mkdir(parents=True)
    (card / "device").symlink_to(gpu_dev)
    _hwmon(sysr, 0, "amdgpu", gpu_dev, {"temp1_input": "61000", "temp1_label": "edge", "power1_average": "9500000"})
    _hwmon(sysr, 1, "jupiter", sysr / "devices" / "platform" / "jupiter", {"fan1_input": "2600", "fan1_label": "Fan"})
    bat = sysr / "class" / "power_supply" / "BAT1"
    _w(bat / "type", "Battery")
    _w(bat / "scope", "System")
    _w(bat / "capacity", "8")
    _w(bat / "status", "Discharging")
    _w(bat / "current_now", "1500000")
    _w(bat / "voltage_now", "8000000")
    pad = sysr / "class" / "power_supply" / "ps-controller-battery"
    _w(pad / "type", "Battery")
    _w(pad / "scope", "Device")
    _w(pad / "capacity", "90")
    return proc, sysr


NVIDIA_OUT = "NVIDIA GeForce RTX 5060 Ti, 46.98, 12, 1026, 16311, 0, 21.92\n"


class TestParsers(unittest.TestCase):
    def test_proc_stat_and_cpu_delta(self) -> None:
        stat = parse_proc_stat(STAT_1)
        self.assertEqual(stat["cpu"], (200, 1000))
        sampler = CpuSampler()
        first = sampler.sample(STAT_1)
        self.assertIsNone(first["percent"])
        second = sampler.sample(STAT_2)
        # busy 200 -> 400 (+200), total 1000 -> 1400 (+400) = 50%
        self.assertEqual(second["percent"], 50.0)
        self.assertEqual(second["cores"], [100.0, 33.3])

    def test_meminfo(self) -> None:
        mem = parse_meminfo(MEMINFO)
        self.assertEqual(mem["total"], 32521752 * 1024)
        self.assertEqual(mem["used"], (32521752 - 27792316) * 1024)
        self.assertEqual(mem["swap_used"], (32521212 - 32495096) * 1024)

    def test_nvidia_smi_float_temp_and_na(self) -> None:
        gpus = parse_nvidia_smi(NVIDIA_OUT + "Other GPU, [N/A], 5, [N/A], [N/A], [N/A], [N/A]\nbad line\n")
        self.assertEqual(len(gpus), 2)
        g = gpus[0]
        self.assertEqual(g["temp_c"], 47.0)
        self.assertEqual(g["util"], 12)
        self.assertEqual(g["vram_total"], 16311 * 1024 * 1024)
        self.assertEqual(g["fan_percent"], 0)
        self.assertEqual(g["power_w"], 21.9)
        self.assertIsNone(gpus[1]["temp_c"])
        self.assertIsNone(gpus[1]["vram_used"])

    def test_fan_watch_only_flags_fans_seen_spinning(self) -> None:
        fw = FanWatch()
        self.assertFalse(fw.update("hdr3", 0))  # unconnected header: never flagged
        self.assertFalse(fw.update("hdr3", 0))
        self.assertFalse(fw.update("cpu", 1127))
        self.assertTrue(fw.update("cpu", 0))  # was spinning, now stopped
        self.assertFalse(fw.update("cpu", None))  # unreadable is not a stall
        self.assertFalse(fw.update("cpu", 900))  # recovered


class TestCollectorFixtures(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def test_nvidia_desktop(self) -> None:
        proc, sysr = build_nvidia_desktop(self.base)
        calls = 0

        async def fake_smi() -> str:
            nonlocal calls
            calls += 1
            return NVIDIA_OUT

        col = TelemetryCollector(
            proc_root=proc,
            sys_root=sysr,
            storage_paths=lambda: [("Home", self.base), ("Home again", self.base)],
            nvidia_runner=fake_smi,
        )
        col.discover()
        col.cpu.sample(STAT_1)
        _w(proc / "stat", STAT_2)
        frame = await col.sample()

        self.assertEqual(frame["type"], "telemetry")
        self.assertEqual(frame["cpu"]["percent"], 50.0)
        self.assertEqual(frame["cpu"]["temp_c"], 38.0)
        self.assertIn("Package id 0", frame["cpu"]["temp_source"])
        self.assertEqual(frame["cpu"]["freq_mhz"], 4900)
        self.assertEqual(frame["cpu"]["load1"], 0.91)

        self.assertEqual(len(frame["gpus"]), 1)
        self.assertEqual(frame["gpus"][0]["vendor"], "nvidia")
        self.assertEqual(frame["gpus"][0]["fan_percent"], 0)
        self.assertEqual(calls, 1)

        fans = {f["label"]: f for f in frame["fans"]}
        self.assertEqual(set(fans), {"Fan 1", "Fan 2", "Fan 3", "Fan 6"})
        self.assertEqual(fans["Fan 2"]["rpm"], 1127)
        self.assertTrue(fans["Fan 2"]["connected"])
        self.assertFalse(fans["Fan 6"]["connected"])  # pwm6=255 but no fan
        self.assertFalse(any(f["stalled"] for f in frame["fans"]))
        self.assertEqual(frame["alerts"], [])

        drives = {d["label"]: d["temp_c"] for d in frame["drives"]}
        self.assertEqual(drives, {"nvme2": 39.9, "nvme1": 50.9})
        self.assertEqual(frame["battery"], [])
        self.assertEqual(len(frame["storage"]), 1)  # same filesystem deduplicated

        # CPU fan dies -> stall alert; unconnected headers stay quiet.
        _w(sysr / "class" / "hwmon" / "hwmon4" / "fan2_input", "0")
        frame2 = await col.sample()
        stalled = [f["label"] for f in frame2["fans"] if f["stalled"]]
        self.assertEqual(stalled, ["Fan 2"])
        self.assertEqual(len(frame2["alerts"]), 1)
        self.assertIn("Fan 2", frame2["alerts"][0]["text"])

    async def test_handheld_fan_stopping_at_idle_is_not_a_stall(self) -> None:
        """Steam Deck OLED: steamdeck_hwmon's fan stops at idle (0 RPM)."""
        proc, sysr = build_amd_handheld(self.base)
        deck = sysr / "class" / "hwmon" / "hwmon1"
        _w(deck / "name", "steamdeck_hwmon")
        _w(deck / "fan1_input", "0")
        _w(deck / "fan1_label", "System Fan")
        col = TelemetryCollector(proc_root=proc, sys_root=sysr, detect_nvidia=False)
        frame = await col.sample()
        fan = frame["fans"][0]
        self.assertTrue(fan["connected"])  # shown, not counted as an empty header
        self.assertFalse(fan["stalled"])
        _w(deck / "fan1_input", "3200")
        await col.sample()
        _w(deck / "fan1_input", "0")
        frame = await col.sample()
        self.assertFalse(frame["fans"][0]["stalled"])
        self.assertFalse(any("stopped" in a["text"] for a in frame["alerts"]))

    async def test_amd_handheld(self) -> None:
        proc, sysr = build_amd_handheld(self.base)
        col = TelemetryCollector(proc_root=proc, sys_root=sysr, detect_nvidia=False)
        frame = await col.sample()

        self.assertIsNone(frame["cpu"]["percent"])  # first sample has no delta yet
        self.assertEqual(frame["cpu"]["temp_c"], 61.0)  # APU falls back to amdgpu edge
        self.assertEqual(frame["cpu"]["temp_source"], "amdgpu")
        gpu = frame["gpus"][0]
        self.assertEqual(gpu["vendor"], "amd")
        self.assertEqual(gpu["util"], 57)
        self.assertEqual(gpu["vram_total"], 1024 * 1024 * 1024)
        self.assertEqual(gpu["power_w"], 9.5)
        self.assertEqual([f["label"] for f in frame["fans"]], ["Fan"])  # amdgpu hwmon not listed as a case fan
        self.assertEqual(len(frame["battery"]), 1)  # controller battery skipped
        bat = frame["battery"][0]
        self.assertEqual(bat["percent"], 8)
        self.assertEqual(bat["power_w"], 12.0)
        self.assertEqual([a["level"] for a in frame["alerts"]], ["warn"])

    async def test_nvidia_failure_backoff(self) -> None:
        proc, sysr = build_nvidia_desktop(self.base)
        calls = 0

        async def broken() -> str:
            nonlocal calls
            calls += 1
            raise RuntimeError("driver gone")

        col = TelemetryCollector(proc_root=proc, sys_root=sysr, nvidia_runner=broken)
        col.discover()
        frame = await col.sample()
        self.assertEqual(frame["gpus"], [])
        await col.sample()
        self.assertEqual(calls, 1)  # second call skipped during backoff

    async def test_sleeping_hybrid_dgpu_is_not_woken(self) -> None:
        proc, sysr = build_nvidia_desktop(self.base)
        _w(sysr / "class" / "drm" / "card1" / "device" / "power" / "runtime_status", "suspended")
        calls = 0

        async def fake_smi() -> str:
            nonlocal calls
            calls += 1
            return NVIDIA_OUT

        col = TelemetryCollector(proc_root=proc, sys_root=sysr, nvidia_runner=fake_smi)
        col.discover()
        frame = await col.sample()
        self.assertEqual(calls, 0)
        self.assertTrue(frame["gpus"][0]["asleep"])
        _w(sysr / "class" / "drm" / "card1" / "device" / "power" / "runtime_status", "active")
        frame = await col.sample()
        self.assertEqual(calls, 1)
        self.assertEqual(frame["gpus"][0]["util"], 12)

    async def test_missing_trees_do_not_crash(self) -> None:
        col = TelemetryCollector(proc_root=self.base / "nope", sys_root=self.base / "nope", detect_nvidia=False)
        frame = await col.sample()
        self.assertIsNone(frame["cpu"]["percent"])
        self.assertEqual(frame["gpus"], [])
        self.assertEqual(frame["fans"], [])


class TestHubLifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        proc, sysr = build_nvidia_desktop(self.base)

        async def fake_smi() -> str:
            return NVIDIA_OUT

        self.collector = TelemetryCollector(proc_root=proc, sys_root=sysr, nvidia_runner=fake_smi)
        self.hub = TelemetryHub(self.collector, interval=0.05)

    async def asyncTearDown(self) -> None:
        await self.hub.stop()
        self._tmp.cleanup()

    async def test_idle_until_subscribed_and_stops_at_zero(self) -> None:
        self.assertFalse(self.hub.running)
        got_a: list[dict] = []
        got_b: list[dict] = []

        async def cb_a(frame: dict) -> None:
            got_a.append(frame)

        async def cb_b(frame: dict) -> None:
            got_b.append(frame)

        self.hub.subscribe("a", cb_a)
        self.hub.subscribe("b", cb_b)
        self.assertTrue(self.hub.running)
        await asyncio.sleep(0.4)
        self.assertGreater(len(got_a), 1)
        self.assertGreater(len(got_b), 1)

        await self.hub.unsubscribe("a")
        self.assertTrue(self.hub.running)  # one watcher left
        await self.hub.unsubscribe("b")
        self.assertFalse(self.hub.running)
        sent = self.hub.samples_sent
        await asyncio.sleep(0.2)
        self.assertEqual(self.hub.samples_sent, sent)  # nothing polled while idle

    async def test_failing_callback_is_dropped(self) -> None:
        async def boom(_frame: dict) -> None:
            raise ConnectionResetError

        self.hub.subscribe("x", boom)
        for _ in range(40):
            await asyncio.sleep(0.05)
            if not self.hub.running:
                break
        self.assertEqual(self.hub.subscriber_count, 0)
        self.assertFalse(self.hub.running)


class TestTelemetryOverWebSocket(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        proc, sysr = build_nvidia_desktop(self.base)
        (self.base / "root").mkdir()

        async def fake_smi() -> str:
            return NVIDIA_OUT

        self.settings = SettingsStore(self.base / "settings")
        fm = FileManager(settings=self.settings, roots=[FileRoot(id="t", label="Test", path=self.base / "root")])
        collector = TelemetryCollector(
            proc_root=proc,
            sys_root=sysr,
            nvidia_runner=fake_smi,
            storage_paths=lambda: [(r.label, r.path) for r in fm.current_roots()],
        )
        self.hub = TelemetryHub(collector, interval=0.05)
        self.server = PocketScopeServer(self.settings, ROOT / "defaults" / "pwa", file_manager=fm, telemetry=self.hub)
        self.client = TestClient(TestServer(self.server.build_app()))
        await self.client.start_server()
        r = await self.client.get(f"/pair?t={self.settings.token}", allow_redirects=False)
        self.assertEqual(r.status, 302)

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        await self.client.close()
        self._tmp.cleanup()

    async def _next(self, ws, kind: str) -> dict:
        while True:
            msg = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
            if msg.get("type") == kind:
                return msg

    async def test_ws_requires_auth(self) -> None:
        self.client.session.cookie_jar.clear()
        r = await self.client.get("/ws")
        self.assertEqual(r.status, 401)
        self.assertFalse(self.hub.running)

    async def test_connect_without_subscribe_stays_idle(self) -> None:
        ws = await self.client.ws_connect("/ws")
        await self._next(ws, "hello")
        await asyncio.sleep(0.15)
        self.assertFalse(self.hub.running)
        await ws.close()

    async def test_subscribe_streams_and_disconnect_stops_collector(self) -> None:
        ws = await self.client.ws_connect("/ws")
        await self._next(ws, "hello")
        await ws.send_json({"type": "subscribe", "topic": "telemetry"})
        state = await self._next(ws, "telemetry_state")
        self.assertTrue(state["active"])
        frame = await self._next(ws, "telemetry")
        self.assertEqual(frame["gpus"][0]["vendor"], "nvidia")
        self.assertEqual(frame["storage"][0]["label"], "Test")
        self.assertTrue(self.hub.running)
        self.assertEqual(self.server.get_state()["monitor_clients"], 1)

        await ws.close()
        for _ in range(40):
            if not self.hub.running:
                break
            await asyncio.sleep(0.025)
        self.assertFalse(self.hub.running)
        self.assertEqual(self.hub.subscriber_count, 0)

    async def test_unsubscribe_stops_but_socket_stays(self) -> None:
        ws = await self.client.ws_connect("/ws")
        await self._next(ws, "hello")
        await ws.send_json({"type": "subscribe", "topic": "telemetry"})
        await self._next(ws, "telemetry")
        await ws.send_json({"type": "unsubscribe", "topic": "telemetry"})
        state = await self._next(ws, "telemetry_state")
        self.assertFalse(state["active"])
        self.assertFalse(self.hub.running)
        await ws.send_str("ping")
        await self._next(ws, "pong")
        await ws.close()


if __name__ == "__main__":
    unittest.main()
