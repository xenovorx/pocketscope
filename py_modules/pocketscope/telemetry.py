"""Zero-overhead live hardware telemetry for PocketScope.

Everything is read from ``/proc`` and ``/sys`` with the Python stdlib, plus an
optional async ``nvidia-smi`` call on NVIDIA systems. The collector runs only
while at least one WebSocket client is subscribed and is cancelled as soon as
the last subscriber leaves, so an unwatched console pays nothing.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

SampleCallback = Callable[[dict[str, Any]], Awaitable[None]]
NvidiaRunner = Callable[[], Awaitable[str]]

_CPU_TEMP_CHIPS = ("coretemp", "k10temp", "zenpower")
_CPU_TEMP_LABELS = ("package id 0", "tctl", "tdie", "tccd1")
_GPU_HWMON_NAMES = ("amdgpu", "nouveau", "i915", "xe")
_IGNORED_FAN_CHIPS = set(_GPU_HWMON_NAMES)
# Motherboard Super-I/O chips: their fan headers may be empty (constant 0 RPM),
# so FanWatch decides "connected" and "stalled". Every other fan chip (a
# handheld's or laptop's embedded controller, e.g. the Steam Deck's
# steamdeck_hwmon / jupiter) drives a real fan that may stop at idle on purpose:
# always connected, never a stall.
_HEADER_FAN_CHIP = re.compile(r"^(nct\d|it8\d|f71|f81|w83|sch5|asb100)")
_NVIDIA_QUERY = "name,temperature.gpu,utilization.gpu,memory.used,memory.total,fan.speed,power.draw"
_NVIDIA_FIELDS = ("name", "temp_c", "util", "vram_used_mib", "vram_total_mib", "fan_percent", "power_w")


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _read_int(path: Path) -> int | None:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _milli_c(value: int | None) -> float | None:
    if value is None or value <= -273000 or value == 0:
        return None
    return round(value / 1000.0, 1)


def _to_float(raw: str) -> float | None:
    raw = raw.strip()
    if not raw or raw.startswith("[") or raw.upper() in {"N/A", "NA"}:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def parse_nvidia_smi(output: str) -> list[dict[str, Any]]:
    """Parse ``nvidia-smi --format=csv,noheader,nounits`` rows into GPU dicts.

    Temperatures may be floats (``46.98``) and unsupported fields show up as
    ``[N/A]``; both are handled. A fan at ``0`` % is normal zero-RPM idle.
    """
    gpus: list[dict[str, Any]] = []
    for idx, line in enumerate(output.splitlines()):
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != len(_NVIDIA_FIELDS) or not parts[0]:
            continue
        vals = dict(zip(_NVIDIA_FIELDS, parts))
        used = _to_float(vals["vram_used_mib"])
        total = _to_float(vals["vram_total_mib"])
        temp = _to_float(vals["temp_c"])
        util = _to_float(vals["util"])
        fan = _to_float(vals["fan_percent"])
        power = _to_float(vals["power_w"])
        gpus.append(
            {
                "id": f"nvidia{idx}",
                "vendor": "nvidia",
                "name": vals["name"],
                "util": round(util) if util is not None else None,
                "temp_c": round(temp, 1) if temp is not None else None,
                "vram_used": int(used * 1024 * 1024) if used is not None else None,
                "vram_total": int(total * 1024 * 1024) if total is not None else None,
                "power_w": round(power, 1) if power is not None else None,
                "fan_percent": round(fan) if fan is not None else None,
                "fan_rpm": None,
            }
        )
    return gpus


# ---------------------------------------------------------------------------
# /proc readers
# ---------------------------------------------------------------------------


def parse_proc_stat(text: str) -> dict[str, tuple[int, int]]:
    """Return ``{cpu_name: (busy_jiffies, total_jiffies)}`` from ``/proc/stat``."""
    out: dict[str, tuple[int, int]] = {}
    for line in text.splitlines():
        if not line.startswith("cpu"):
            continue
        parts = line.split()
        try:
            nums = [int(x) for x in parts[1:]]
        except ValueError:
            continue
        if len(nums) < 4:
            continue
        # user nice system idle iowait irq softirq steal [guest guest_nice]
        # guest time is already counted in user/nice, so only sum the first 8.
        nums = nums[:8]
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums)
        out[parts[0]] = (total - idle, total)
    return out


def parse_meminfo(text: str) -> dict[str, int]:
    """Return memory figures in bytes from ``/proc/meminfo``."""
    kb: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        fields = rest.split()
        if fields and fields[0].isdigit():
            kb[key.strip()] = int(fields[0])
    total = kb.get("MemTotal", 0) * 1024
    available = kb.get("MemAvailable", kb.get("MemFree", 0)) * 1024
    swap_total = kb.get("SwapTotal", 0) * 1024
    swap_free = kb.get("SwapFree", 0) * 1024
    return {
        "total": total,
        "available": available,
        "used": max(0, total - available),
        "swap_total": swap_total,
        "swap_used": max(0, swap_total - swap_free),
    }


class CpuSampler:
    """Turns successive ``/proc/stat`` readings into busy percentages."""

    def __init__(self) -> None:
        self._prev: dict[str, tuple[int, int]] = {}

    def reset(self) -> None:
        self._prev = {}

    def sample(self, stat_text: str) -> dict[str, Any]:
        cur = parse_proc_stat(stat_text)
        prev = self._prev
        self._prev = cur

        def pct(name: str) -> float | None:
            if name not in cur or name not in prev:
                return None
            busy = cur[name][0] - prev[name][0]
            total = cur[name][1] - prev[name][1]
            if total <= 0:
                return 0.0
            return round(max(0.0, min(100.0, busy * 100.0 / total)), 1)

        core_names = sorted(
            (n for n in cur if n != "cpu" and n[3:].isdigit()),
            key=lambda n: int(n[3:]),
        )
        return {
            "percent": pct("cpu"),
            "cores": [pct(n) for n in core_names],
        }


# ---------------------------------------------------------------------------
# /sys discovery
# ---------------------------------------------------------------------------


@dataclass
class HwmonChip:
    name: str
    path: Path
    device: str
    temps: dict[str, Path] = field(default_factory=dict)
    temp_labels: dict[str, str] = field(default_factory=dict)
    fans: dict[str, Path] = field(default_factory=dict)
    fan_labels: dict[str, str] = field(default_factory=dict)
    power: Path | None = None


_TEMP_RE = re.compile(r"^temp(\d+)_input$")
_FAN_RE = re.compile(r"^fan(\d+)_input$")


def _scan_chip(path: Path) -> HwmonChip | None:
    name = _read_text(path / "name")
    if not name:
        return None
    try:
        device = os.path.realpath(path / "device")
    except OSError:
        device = ""
    chip = HwmonChip(name=name, path=path, device=device)
    try:
        entries = sorted(os.listdir(path))
    except OSError:
        return chip
    for entry in entries:
        m = _TEMP_RE.match(entry)
        if m:
            idx = m.group(1)
            chip.temps[idx] = path / entry
            chip.temp_labels[idx] = _read_text(path / f"temp{idx}_label") or f"temp{idx}"
            continue
        m = _FAN_RE.match(entry)
        if m:
            idx = m.group(1)
            chip.fans[idx] = path / entry
            chip.fan_labels[idx] = _read_text(path / f"fan{idx}_label") or f"Fan {idx}"
    for candidate in ("power1_average", "power1_input"):
        if (path / candidate).exists():
            chip.power = path / candidate
            break
    return chip


def scan_hwmon(sys_root: Path) -> list[HwmonChip]:
    base = sys_root / "class" / "hwmon"
    chips: list[HwmonChip] = []
    try:
        names = os.listdir(base)
    except OSError:
        return chips

    def order(n: str) -> tuple[int, str]:
        digits = n[5:]
        return (int(digits) if digits.isdigit() else 1 << 30, n)

    for entry in sorted(names, key=order):
        chip = _scan_chip(base / entry)
        if chip is not None:
            chips.append(chip)
    return chips


@dataclass
class AmdGpu:
    id: str
    device: Path
    hwmon: HwmonChip | None


def scan_amd_gpus(sys_root: Path, chips: Iterable[HwmonChip]) -> list[AmdGpu]:
    base = sys_root / "class" / "drm"
    gpus: list[AmdGpu] = []
    try:
        names = sorted(n for n in os.listdir(base) if re.fullmatch(r"card\d+", n))
    except OSError:
        return gpus
    chips_by_device = {c.device: c for c in chips if c.name == "amdgpu"}
    for name in names:
        dev = base / name / "device"
        if _read_text(dev / "vendor") != "0x1002":
            continue
        if not (dev / "gpu_busy_percent").exists():
            continue
        try:
            real_dev = os.path.realpath(dev)
        except OSError:
            real_dev = ""
        gpus.append(AmdGpu(id=name, device=dev, hwmon=chips_by_device.get(real_dev)))
    return gpus


def nvidia_devices(sys_root: Path) -> list[Path]:
    base = sys_root / "class" / "drm"
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    return [
        base / n / "device"
        for n in names
        if re.fullmatch(r"card\d+", n) and _read_text(base / n / "device" / "vendor") == "0x10de"
    ]


def has_nvidia_gpu(sys_root: Path) -> bool:
    return bool(nvidia_devices(sys_root))


def nvidia_asleep(devices: list[Path]) -> bool:
    """True when every NVIDIA card is runtime-suspended (hybrid laptops).

    Calling nvidia-smi would wake the dGPU and cost battery, so skip it.
    """
    if not devices:
        return False
    return all(_read_text(d / "power" / "runtime_status") == "suspended" for d in devices)


@dataclass
class Battery:
    name: str
    path: Path


def scan_batteries(sys_root: Path) -> list[Battery]:
    base = sys_root / "class" / "power_supply"
    out: list[Battery] = []
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return out
    for name in names:
        path = base / name
        if _read_text(path / "type") != "Battery":
            continue
        # Controllers, mice and headsets report scope=Device; skip them.
        if (_read_text(path / "scope") or "").lower() == "device":
            continue
        out.append(Battery(name=name, path=path))
    return out


def read_battery(bat: Battery) -> dict[str, Any]:
    p = bat.path
    capacity = _read_int(p / "capacity")
    status = _read_text(p / "status") or "Unknown"
    power_uw = _read_int(p / "power_now")
    if power_uw is None:
        current = _read_int(p / "current_now")
        voltage = _read_int(p / "voltage_now")
        if current is not None and voltage is not None:
            power_uw = int(abs(current) * voltage / 1_000_000)
    return {
        "name": bat.name,
        "percent": capacity,
        "status": status,
        "power_w": round(abs(power_uw) / 1_000_000, 1) if power_uw is not None else None,
    }


# ---------------------------------------------------------------------------
# Fan stall tracking
# ---------------------------------------------------------------------------


class FanWatch:
    """Flags fans that were seen spinning and then dropped to 0 RPM.

    Unconnected motherboard headers report a constant 0 RPM (and some even
    show an active PWM duty), so only a fan that has been seen above 0 RPM
    during this plugin's lifetime can be flagged as stalled. Memory survives
    collector pauses so a fan that died while nobody was watching is still
    flagged when the phone comes back.
    """

    def __init__(self) -> None:
        self._seen_spinning: set[str] = set()

    def update(self, fan_id: str, rpm: int | None) -> bool:
        if rpm is None:
            return False
        if rpm > 0:
            self._seen_spinning.add(fan_id)
            return False
        return fan_id in self._seen_spinning

    def seen(self, fan_id: str) -> bool:
        return fan_id in self._seen_spinning


# ---------------------------------------------------------------------------
# Collector
# ---------------------------------------------------------------------------


class TelemetryCollector:
    """Samples hardware state; one instance per plugin process."""

    def __init__(
        self,
        proc_root: Path | str = "/proc",
        sys_root: Path | str = "/sys",
        storage_paths: Callable[[], list[tuple[str, Path]]] | None = None,
        nvidia_runner: NvidiaRunner | None = None,
        detect_nvidia: bool = True,
        logger: logging.Logger | None = None,
    ) -> None:
        self.proc_root = Path(proc_root)
        self.sys_root = Path(sys_root)
        self.storage_paths = storage_paths or (lambda: [])
        self.logger = logger or logging.getLogger("pocketscope.telemetry")
        self.cpu = CpuSampler()
        self.fans = FanWatch()
        self._chips: list[HwmonChip] | None = None
        self._amd: list[AmdGpu] = []
        self._batteries: list[Battery] = []
        self._freq_paths: list[Path] = []
        self._nvidia_runner = nvidia_runner
        self._detect_nvidia = detect_nvidia
        self._nvidia_enabled = False
        self._nvidia_fail_count = 0
        self._nvidia_retry_at = 0.0
        self._nvidia_last: list[dict[str, Any]] = []
        self._nvidia_devices: list[Path] = []

    # -- discovery ---------------------------------------------------------

    def discover(self) -> None:
        """(Re)scan sensors. Called when the collector starts."""
        self._chips = scan_hwmon(self.sys_root)
        self._amd = scan_amd_gpus(self.sys_root, self._chips)
        self._batteries = scan_batteries(self.sys_root)
        cpu_base = self.sys_root / "devices" / "system" / "cpu"
        freq: list[Path] = []
        try:
            for n in os.listdir(cpu_base):
                if re.fullmatch(r"cpu\d+", n):
                    f = cpu_base / n / "cpufreq" / "scaling_cur_freq"
                    if f.exists():
                        freq.append(f)
        except OSError:
            pass
        self._freq_paths = freq
        self.cpu.reset()
        self._nvidia_devices = nvidia_devices(self.sys_root)
        if self._nvidia_runner is not None:
            self._nvidia_enabled = True
        elif self._detect_nvidia and has_nvidia_gpu(self.sys_root):
            binary = shutil.which("nvidia-smi")
            if binary:
                self._nvidia_runner = _make_nvidia_runner(binary)
                self._nvidia_enabled = True
        self._nvidia_fail_count = 0
        self._nvidia_retry_at = 0.0

    # -- sampling ----------------------------------------------------------

    def _cpu_temp(self, chips: list[HwmonChip]) -> tuple[float | None, str]:
        for chip in chips:
            if chip.name not in _CPU_TEMP_CHIPS:
                continue
            for want in _CPU_TEMP_LABELS:
                for idx, label in chip.temp_labels.items():
                    if label.lower() == want:
                        val = _milli_c(_read_int(chip.temps[idx]))
                        if val is not None:
                            return val, f"{chip.name} {label}"
            temps = [_milli_c(_read_int(p)) for p in chip.temps.values()]
            temps = [t for t in temps if t is not None]
            if temps:
                return max(temps), chip.name
        # APUs (Steam Deck) without k10temp: fall back to the amdgpu sensor.
        for gpu in self._amd:
            if gpu.hwmon and "1" in gpu.hwmon.temps:
                val = _milli_c(_read_int(gpu.hwmon.temps["1"]))
                if val is not None:
                    return val, "amdgpu"
        for chip in chips:
            if chip.name == "acpitz" and chip.temps:
                val = _milli_c(_read_int(next(iter(chip.temps.values()))))
                if val is not None:
                    return val, "acpitz"
        return None, ""

    def _drive_temps(self, chips: list[HwmonChip]) -> list[dict[str, Any]]:
        drives: list[dict[str, Any]] = []
        for chip in chips:
            if chip.name not in ("nvme", "drivetemp"):
                continue
            idx = "1" if "1" in chip.temps else next(iter(chip.temps), None)
            if idx is None:
                continue
            val = _milli_c(_read_int(chip.temps[idx]))
            if val is None:
                continue
            label = os.path.basename(chip.device) or chip.path.name
            drives.append({"id": chip.path.name, "label": label, "temp_c": val})
        return drives

    def _fan_readings(self, chips: list[HwmonChip]) -> list[dict[str, Any]]:
        fans: list[dict[str, Any]] = []
        for chip in chips:
            if chip.name in _IGNORED_FAN_CHIPS:
                continue
            for idx, path in sorted(chip.fans.items(), key=lambda kv: int(kv[0])):
                rpm = _read_int(path)
                fan_id = f"{chip.name}:{chip.path.name}:fan{idx}"
                if _HEADER_FAN_CHIP.match(chip.name):
                    stalled = self.fans.update(fan_id, rpm)
                    connected = self.fans.seen(fan_id)
                else:
                    stalled, connected = False, True
                fans.append(
                    {
                        "id": fan_id,
                        "label": chip.fan_labels.get(idx, f"Fan {idx}"),
                        "chip": chip.name,
                        "rpm": rpm,
                        "connected": connected,
                        "stalled": stalled,
                    }
                )
        return fans

    def _amd_readings(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for gpu in self._amd:
            dev = gpu.device
            temp = None
            power = None
            fan_rpm = None
            if gpu.hwmon:
                # temp1 = edge, temp2 = junction (hotspot) when present.
                temp = _milli_c(_read_int(gpu.hwmon.temps["1"])) if "1" in gpu.hwmon.temps else None
                if gpu.hwmon.power is not None:
                    uw = _read_int(gpu.hwmon.power)
                    power = round(uw / 1_000_000, 1) if uw is not None else None
                if "1" in gpu.hwmon.fans:
                    fan_rpm = _read_int(gpu.hwmon.fans["1"])
            out.append(
                {
                    "id": gpu.id,
                    "vendor": "amd",
                    "name": "AMD GPU",
                    "util": _read_int(dev / "gpu_busy_percent"),
                    "temp_c": temp,
                    "vram_used": _read_int(dev / "mem_info_vram_used"),
                    "vram_total": _read_int(dev / "mem_info_vram_total"),
                    "power_w": power,
                    "fan_percent": None,
                    "fan_rpm": fan_rpm,
                }
            )
        return out

    def _storage(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[tuple[int, int, int]] = set()
        for label, path in self.storage_paths():
            try:
                st = os.statvfs(path)
            except OSError:
                continue
            key = (st.f_fsid, st.f_blocks, st.f_frsize)
            if key in seen:
                continue
            seen.add(key)
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            if total <= 0:
                continue
            out.append({"label": label, "total": total, "free": free, "used": max(0, total - st.f_bfree * st.f_frsize)})
        return out

    def _cpu_freq_mhz(self) -> int | None:
        vals = [_read_int(p) for p in self._freq_paths]
        vals = [v for v in vals if v]
        return round(max(vals) / 1000) if vals else None

    def sample_sync(self) -> dict[str, Any]:
        """Read all sysfs / procfs sensors (blocking, run in a worker thread)."""
        if self._chips is None:
            self.discover()
        chips = self._chips or []
        stat = _read_text(self.proc_root / "stat") or ""
        meminfo = _read_text(self.proc_root / "meminfo") or ""
        loadavg = (_read_text(self.proc_root / "loadavg") or "").split()
        cpu = self.cpu.sample(stat)
        cpu_temp, cpu_temp_src = self._cpu_temp(chips)
        cpu.update(
            {
                "temp_c": cpu_temp,
                "temp_source": cpu_temp_src,
                "freq_mhz": self._cpu_freq_mhz(),
                "load1": float(loadavg[0]) if loadavg else None,
            }
        )
        return {
            "cpu": cpu,
            "mem": parse_meminfo(meminfo),
            "gpus": self._amd_readings(),
            "fans": self._fan_readings(chips),
            "drives": self._drive_temps(chips),
            "battery": [read_battery(b) for b in self._batteries],
            "storage": self._storage(),
        }

    async def _nvidia_sample(self) -> list[dict[str, Any]]:
        if not self._nvidia_enabled or self._nvidia_runner is None:
            return []
        if nvidia_asleep(self._nvidia_devices):
            return [
                {
                    "id": "nvidia0",
                    "vendor": "nvidia",
                    "name": "NVIDIA GPU (asleep)",
                    "util": 0,
                    "temp_c": None,
                    "vram_used": None,
                    "vram_total": None,
                    "power_w": None,
                    "fan_percent": None,
                    "fan_rpm": None,
                    "asleep": True,
                }
            ]
        now = time.monotonic()
        if now < self._nvidia_retry_at:
            return []
        try:
            out = await asyncio.wait_for(self._nvidia_runner(), timeout=2.0)
            gpus = parse_nvidia_smi(out)
            if not gpus:
                raise RuntimeError("nvidia-smi returned no rows")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - any failure triggers backoff
            self._nvidia_fail_count += 1
            delay = min(60.0, 2.0 ** self._nvidia_fail_count)
            self._nvidia_retry_at = now + delay
            self.logger.warning("nvidia-smi failed (%s); retrying in %.0fs", exc, delay)
            return []
        self._nvidia_fail_count = 0
        self._nvidia_last = gpus
        return gpus

    async def sample(self) -> dict[str, Any]:
        """One complete telemetry frame (sysfs in a thread + nvidia-smi concurrently)."""
        sysfs_task = asyncio.to_thread(self.sample_sync)
        nvidia_task = self._nvidia_sample()
        data, nvidia = await asyncio.gather(sysfs_task, nvidia_task)
        data["gpus"] = list(nvidia) + data["gpus"]
        data["alerts"] = _alerts(data)
        data["type"] = "telemetry"
        data["ts"] = time.time()
        return data


def _alerts(data: dict[str, Any]) -> list[dict[str, str]]:
    alerts: list[dict[str, str]] = []
    for fan in data.get("fans", []):
        if fan.get("stalled"):
            alerts.append({"level": "err", "text": f"{fan['label']} ({fan['chip']}) stopped: 0 RPM"})
    temp = data.get("cpu", {}).get("temp_c")
    if temp is not None and temp >= 95:
        alerts.append({"level": "err", "text": f"CPU at {temp:.0f} °C"})
    for gpu in data.get("gpus", []):
        t = gpu.get("temp_c")
        if t is not None and t >= 90:
            alerts.append({"level": "err", "text": f"{gpu['name']} at {t:.0f} °C"})
    for bat in data.get("battery", []):
        pct = bat.get("percent")
        if pct is not None and pct <= 10 and bat.get("status") == "Discharging":
            alerts.append({"level": "warn", "text": f"Battery {pct}%"})
    return alerts


def _make_nvidia_runner(binary: str) -> NvidiaRunner:
    async def run() -> str:
        proc = await asyncio.create_subprocess_exec(
            binary,
            f"--query-gpu={_NVIDIA_QUERY}",
            "--format=csv,noheader,nounits",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out, _ = await proc.communicate()
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        if proc.returncode != 0:
            raise RuntimeError(f"nvidia-smi exit {proc.returncode}")
        return out.decode("utf-8", errors="replace")

    return run


class TelemetryHub:
    """Runs the 1 Hz polling task only while at least one subscriber exists."""

    def __init__(
        self,
        collector: TelemetryCollector,
        interval: float = 1.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self.collector = collector
        self.interval = interval
        self.logger = logger or logging.getLogger("pocketscope.telemetry")
        self._subscribers: dict[object, SampleCallback] = {}
        self._task: asyncio.Task[None] | None = None
        self.samples_sent = 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def subscribe(self, key: object, callback: SampleCallback) -> None:
        self._subscribers[key] = callback
        if not self.running:
            self._task = asyncio.create_task(self._loop(), name="pocketscope-telemetry")
            self.logger.info("Telemetry collector started")

    async def unsubscribe(self, key: object) -> None:
        self._subscribers.pop(key, None)
        if not self._subscribers:
            await self.stop()

    async def stop(self) -> None:
        self._subscribers.clear()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                self.logger.exception("Telemetry task failed during stop")
            self.logger.info("Telemetry collector stopped")

    async def _loop(self) -> None:
        await asyncio.to_thread(self.collector.discover)
        # Prime the CPU delta so the first frame already carries a percentage.
        await asyncio.to_thread(self.collector.cpu.sample, _read_text(self.collector.proc_root / "stat") or "")
        await asyncio.sleep(min(self.interval, 0.25))
        loop = asyncio.get_running_loop()
        while self._subscribers:
            started = loop.time()
            try:
                frame = await self.collector.sample()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                self.logger.exception("Telemetry sample failed")
                frame = None
            if frame is not None:
                for key, callback in list(self._subscribers.items()):
                    try:
                        await callback(frame)
                    except Exception:  # noqa: BLE001
                        self._subscribers.pop(key, None)
                self.samples_sent += 1
            elapsed = loop.time() - started
            await asyncio.sleep(max(0.05, self.interval - elapsed))
        self._task = None
