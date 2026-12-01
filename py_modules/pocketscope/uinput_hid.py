"""Pure-Python Linux ``uinput`` virtual keyboard + relative pointer.

No external dependencies: ``fcntl.ioctl`` + ``struct``. The virtual device is
created lazily on the first input request and destroyed after an idle timeout
(and on plugin unload), so no stale input devices linger on the console.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import struct
import time
from dataclasses import dataclass
from typing import Any, Callable

try:  # fcntl is Linux-only; keep the module importable for tests elsewhere.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

UINPUT_PATH = "/dev/uinput"

# linux/input-event-codes.h
EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
SYN_REPORT = 0
REL_X = 0x00
REL_Y = 0x01
REL_HWHEEL = 0x06
REL_WHEEL = 0x08
BTN_LEFT = 0x110
BTN_RIGHT = 0x111
BTN_MIDDLE = 0x112
BUS_VIRTUAL = 0x06


def _ioc(direction: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord("U") << 8) | nr


_IOC_NONE = 0
_IOC_WRITE = 1
UI_DEV_CREATE = _ioc(_IOC_NONE, 1, 0)
UI_DEV_DESTROY = _ioc(_IOC_NONE, 2, 0)
UINPUT_SETUP = struct.Struct("<HHHH80sI")  # struct uinput_setup, 92 bytes
UI_DEV_SETUP = _ioc(_IOC_WRITE, 3, UINPUT_SETUP.size)
UI_SET_EVBIT = _ioc(_IOC_WRITE, 100, 4)
UI_SET_KEYBIT = _ioc(_IOC_WRITE, 101, 4)
UI_SET_RELBIT = _ioc(_IOC_WRITE, 102, 4)
INPUT_EVENT = struct.Struct("llHHi")  # struct input_event (64-bit timeval), 24 bytes

DEVICE_NAME = b"PocketScope Virtual Input"

# fmt: off
KEY = {
    "ESC": 1, "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "MINUS": 12, "EQUAL": 13, "BACKSPACE": 14, "TAB": 15,
    "Q": 16, "W": 17, "E": 18, "R": 19, "T": 20, "Y": 21, "U": 22, "I": 23, "O": 24, "P": 25,
    "LEFTBRACE": 26, "RIGHTBRACE": 27, "ENTER": 28, "LEFTCTRL": 29,
    "A": 30, "S": 31, "D": 32, "F": 33, "G": 34, "H": 35, "J": 36, "K": 37, "L": 38,
    "SEMICOLON": 39, "APOSTROPHE": 40, "GRAVE": 41, "LEFTSHIFT": 42, "BACKSLASH": 43,
    "Z": 44, "X": 45, "C": 46, "V": 47, "B": 48, "N": 49, "M": 50,
    "COMMA": 51, "DOT": 52, "SLASH": 53, "RIGHTSHIFT": 54, "LEFTALT": 56, "SPACE": 57,
    "CAPSLOCK": 58,
    "F1": 59, "F2": 60, "F3": 61, "F4": 62, "F5": 63, "F6": 64, "F7": 65, "F8": 66, "F9": 67, "F10": 68,
    "F11": 87, "F12": 88,
    "RIGHTCTRL": 97, "SYSRQ": 99, "RIGHTALT": 100, "HOME": 102, "UP": 103, "PAGEUP": 104,
    "LEFT": 105, "RIGHT": 106, "END": 107, "DOWN": 108, "PAGEDOWN": 109, "INSERT": 110,
    "DELETE": 111, "MUTE": 113, "VOLUMEDOWN": 114, "VOLUMEUP": 115, "LEFTMETA": 125,
    "PLAYPAUSE": 164,
}
# fmt: on

# US QWERTY: character -> (key name, needs shift)
_UNSHIFTED = {
    "-": "MINUS", "=": "EQUAL", "[": "LEFTBRACE", "]": "RIGHTBRACE", ";": "SEMICOLON",
    "'": "APOSTROPHE", "`": "GRAVE", "\\": "BACKSLASH", ",": "COMMA", ".": "DOT", "/": "SLASH",
    " ": "SPACE", "\n": "ENTER", "\t": "TAB",
}
_SHIFTED = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
    "_": "MINUS", "+": "EQUAL", "{": "LEFTBRACE", "}": "RIGHTBRACE", ":": "SEMICOLON",
    '"': "APOSTROPHE", "~": "GRAVE", "|": "BACKSLASH", "<": "COMMA", ">": "DOT", "?": "SLASH",
}

MODIFIERS = {
    "CTRL": "LEFTCTRL", "CONTROL": "LEFTCTRL", "SHIFT": "LEFTSHIFT", "ALT": "LEFTALT",
    "SUPER": "LEFTMETA", "META": "LEFTMETA", "WIN": "LEFTMETA",
}
KEY_ALIASES = {
    "ESCAPE": "ESC", "RETURN": "ENTER", "DEL": "DELETE", "INS": "INSERT", "PGUP": "PAGEUP",
    "PGDN": "PAGEDOWN", "PAGE_UP": "PAGEUP", "PAGE_DOWN": "PAGEDOWN", "PRINTSCREEN": "SYSRQ",
    "PRTSC": "SYSRQ", "ARROWUP": "UP", "ARROWDOWN": "DOWN", "ARROWLEFT": "LEFT",
    "ARROWRIGHT": "RIGHT", "SPACEBAR": "SPACE", "BKSP": "BACKSPACE", "PLUS": "EQUAL",
}
BUTTONS = {"left": BTN_LEFT, "right": BTN_RIGHT, "middle": BTN_MIDDLE}


class InputError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def char_to_key(ch: str) -> tuple[int, bool] | None:
    """Map one character to ``(keycode, shift)`` on a US QWERTY layout."""
    if len(ch) != 1:
        return None
    if "a" <= ch <= "z":
        return KEY[ch.upper()], False
    if "A" <= ch <= "Z":
        return KEY[ch], True
    if "0" <= ch <= "9":
        return KEY[ch], False
    if ch in _UNSHIFTED:
        return KEY[_UNSHIFTED[ch]], False
    if ch in _SHIFTED:
        return KEY[_SHIFTED[ch]], True
    if ch == "\r":
        return None
    return None


@dataclass(frozen=True)
class Combo:
    modifiers: tuple[int, ...]
    key: int


def parse_combo(spec: str) -> Combo:
    """Parse ``"Ctrl+Shift+Esc"`` / ``"Alt+F4"`` / ``"Enter"`` / ``"a"``."""
    spec = (spec or "").strip()
    if not spec or len(spec) > 64:
        raise InputError(400, "Key name required")
    # Allow a literal "+" as the final key ("Ctrl++").
    if spec.endswith("++"):
        parts = spec[:-2].split("+") + ["+"]
    else:
        parts = spec.split("+")
    if any(p.strip() == "" for p in parts):
        raise InputError(400, f"Invalid key combo: {spec}")
    *mod_names, key_name = [p.strip() for p in parts]
    mods: list[int] = []
    for name in mod_names:
        mod = MODIFIERS.get(name.upper())
        if mod is None:
            raise InputError(400, f"Unknown modifier: {name}")
        code = KEY[mod]
        if code not in mods:
            mods.append(code)
    upper = key_name.upper()
    upper = KEY_ALIASES.get(upper, upper)
    if upper in MODIFIERS and not mod_names:
        return Combo((), KEY[MODIFIERS[upper]])
    if upper in KEY:
        return Combo(tuple(mods), KEY[upper])
    mapped = char_to_key(key_name) if len(key_name) == 1 else None
    if mapped is None:
        raise InputError(400, f"Unknown key: {key_name}")
    code, shift = mapped
    if shift and KEY["LEFTSHIFT"] not in mods:
        mods.append(KEY["LEFTSHIFT"])
    return Combo(tuple(mods), code)


def _all_keycodes() -> list[int]:
    return sorted(set(KEY.values()))


class UInputDevice:
    """Thin synchronous wrapper around one ``/dev/uinput`` file descriptor."""

    def __init__(
        self,
        path: str = UINPUT_PATH,
        opener: Callable[[str, int], int] = os.open,
        ioctl: Callable[[int, int, Any], Any] | None = None,
        writer: Callable[[int, bytes], int] = os.write,
        closer: Callable[[int], None] = os.close,
    ) -> None:
        self.path = path
        self._open = opener
        self._ioctl = ioctl or (fcntl.ioctl if fcntl is not None else None)
        self._write = writer
        self._close = closer
        self.fd: int | None = None

    @property
    def is_open(self) -> bool:
        return self.fd is not None

    def create(self) -> None:
        if self.fd is not None:
            return
        if self._ioctl is None:
            raise InputError(503, "uinput is not supported on this platform")
        try:
            fd = self._open(self.path, os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError as exc:
            raise InputError(503, f"{self.path} is missing (is the uinput kernel module loaded?)") from exc
        except PermissionError as exc:
            raise InputError(
                403,
                f"No write access to {self.path}. Steam's udev rules normally grant it to the "
                "logged-in user; add a uaccess rule or the input group on this distro.",
            ) from exc
        except OSError as exc:
            raise InputError(503, f"Cannot open {self.path}: {exc.strerror or exc}") from exc
        try:
            ioctl = self._ioctl
            ioctl(fd, UI_SET_EVBIT, EV_KEY)
            ioctl(fd, UI_SET_EVBIT, EV_REL)
            ioctl(fd, UI_SET_EVBIT, EV_SYN)
            for code in _all_keycodes():
                ioctl(fd, UI_SET_KEYBIT, code)
            for btn in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE):
                ioctl(fd, UI_SET_KEYBIT, btn)
            for rel in (REL_X, REL_Y, REL_WHEEL, REL_HWHEEL):
                ioctl(fd, UI_SET_RELBIT, rel)
            setup = UINPUT_SETUP.pack(BUS_VIRTUAL, 0, 0, 1, DEVICE_NAME, 0)
            ioctl(fd, UI_DEV_SETUP, setup)
            ioctl(fd, UI_DEV_CREATE)
        except OSError as exc:
            self._close(fd)
            raise InputError(503, f"uinput setup failed: {exc.strerror or exc}") from exc
        self.fd = fd

    def destroy(self) -> None:
        fd = self.fd
        self.fd = None
        if fd is None:
            return
        try:
            if self._ioctl is not None:
                self._ioctl(fd, UI_DEV_DESTROY)
        except OSError:
            pass
        finally:
            try:
                self._close(fd)
            except OSError:
                pass

    def emit(self, events: list[tuple[int, int, int]]) -> None:
        """Write events followed by one ``SYN_REPORT``."""
        if self.fd is None:
            raise InputError(503, "Virtual input device is not open")
        payload = b"".join(INPUT_EVENT.pack(0, 0, t, c, v) for t, c, v in events)
        payload += INPUT_EVENT.pack(0, 0, EV_SYN, SYN_REPORT, 0)
        try:
            self._write(self.fd, payload)
        except BlockingIOError:
            pass  # kernel buffer full: drop this frame rather than stall the loop
        except OSError as exc:
            if exc.errno in (errno.ENODEV, errno.EBADF):
                self.fd = None
            raise InputError(503, f"uinput write failed: {exc.strerror or exc}") from exc


class VirtualInput:
    """Async high-level keyboard/pointer on top of :class:`UInputDevice`."""

    def __init__(
        self,
        device: UInputDevice | None = None,
        idle_timeout: float = 300.0,
        settle_delay: float = 0.6,
        key_delay: float = 0.012,
        max_text: int = 2000,
        logger: logging.Logger | None = None,
    ) -> None:
        self.device = device or UInputDevice()
        self.idle_timeout = idle_timeout
        self.settle_delay = settle_delay
        self.key_delay = key_delay
        self.max_text = max_text
        self.logger = logger or logging.getLogger("pocketscope.input")
        self._lock = asyncio.Lock()
        self._create_lock = asyncio.Lock()
        self._typing = False
        self._cancel = False
        self._last_used = 0.0
        self._idle_task: asyncio.Task[None] | None = None
        self._held_buttons: set[int] = set()
        self._rem_x = 0.0
        self._rem_y = 0.0
        self.last_error = ""

    # -- lifecycle -----------------------------------------------------------

    def status(self) -> dict[str, Any]:
        path = self.device.path
        available = os.path.exists(path) and os.access(path, os.W_OK)
        error = self.last_error
        if not available and not error:
            error = f"{path} is missing" if not os.path.exists(path) else f"No write access to {path}"
        return {
            "available": available,
            "device_active": self.device.is_open,
            "typing": self._typing,
            "error": error,
        }

    async def _ensure(self) -> None:
        self._last_used = time.monotonic()
        if self.device.is_open:
            return
        async with self._create_lock:
            if self.device.is_open:
                return
            try:
                self.device.create()
            except InputError as exc:
                self.last_error = exc.message
                raise
            self.last_error = ""
            self.logger.info("PocketScope virtual input device created")
            # Give udev + the compositor (libinput) time to pick up the new device.
            if self.settle_delay > 0:
                await asyncio.sleep(self.settle_delay)
            self._last_used = time.monotonic()
            if self._idle_task is None or self._idle_task.done():
                self._idle_task = asyncio.create_task(self._idle_watch(), name="pocketscope-uinput-idle")

    async def _idle_watch(self) -> None:
        while self.device.is_open:
            remaining = self.idle_timeout - (time.monotonic() - self._last_used)
            if remaining <= 0 and not self._typing and not self._held_buttons:
                self._destroy()
                self.logger.info("PocketScope virtual input device removed after idle timeout")
                return
            await asyncio.sleep(max(0.05, remaining if remaining > 0 else self.idle_timeout / 4))

    def _destroy(self) -> None:
        if self.device.is_open:
            try:
                self._release_all_sync()
            except InputError:
                pass
        self.device.destroy()
        self._held_buttons.clear()

    async def close(self) -> None:
        task = self._idle_task
        self._idle_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._destroy()

    def _release_all_sync(self) -> None:
        if self._held_buttons:
            self.device.emit([(EV_KEY, b, 0) for b in sorted(self._held_buttons)])
            self._held_buttons.clear()

    # -- keyboard --------------------------------------------------------------

    async def _tap(self, mods: tuple[int, ...], key: int, hold: float | None = None) -> None:
        dev = self.device
        pressed: list[int] = []
        try:
            for m in mods:
                dev.emit([(EV_KEY, m, 1)])
                pressed.append(m)
            dev.emit([(EV_KEY, key, 1)])
            pressed.append(key)
            await asyncio.sleep(hold if hold is not None else self.key_delay)
        finally:
            for code in reversed(pressed):
                try:
                    dev.emit([(EV_KEY, code, 0)])
                except InputError:
                    break
            await asyncio.sleep(self.key_delay)

    async def press_combo(self, spec: str) -> dict[str, Any]:
        combo = parse_combo(spec)
        if self._lock.locked():
            raise InputError(409, "Still typing; cancel it first")
        async with self._lock:
            await self._ensure()
            # Hold a little longer than when typing so games that poll key state see it.
            await self._tap(combo.modifiers, combo.key, hold=0.04)
            self._last_used = time.monotonic()
        return {"ok": True, "key": spec}

    def plan_text(self, text: str) -> tuple[list[tuple[int, bool]], int]:
        """Return the key sequence for ``text`` and how many chars were skipped."""
        seq: list[tuple[int, bool]] = []
        skipped = 0
        for ch in text.replace("\r\n", "\n"):
            mapped = char_to_key(ch)
            if mapped is None:
                if ch != "\r":
                    skipped += 1
                continue
            seq.append(mapped)
        return seq, skipped

    async def type_text(self, text: str, enter: bool = False) -> dict[str, Any]:
        if len(text) > self.max_text:
            raise InputError(413, f"Text too long (max {self.max_text} characters)")
        seq, skipped = self.plan_text(text)
        if enter:
            seq.append((KEY["ENTER"], False))
        if not seq:
            raise InputError(400, "Nothing to type (only US-keyboard characters can be typed; use Paste)")
        if self._lock.locked():
            raise InputError(409, "Still sending the previous input")
        async with self._lock:
            await self._ensure()
            self._typing = True
            self._cancel = False
            shift = KEY["LEFTSHIFT"]
            sent = 0
            try:
                for code, need_shift in seq:
                    if self._cancel:
                        break
                    await self._tap((shift,) if need_shift else (), code)
                    sent += 1
                    self._last_used = time.monotonic()
            finally:
                self._typing = False
                cancelled = self._cancel
                self._cancel = False
        typed = min(sent, len(seq) - (1 if enter else 0))
        return {"ok": True, "typed": typed, "skipped": skipped, "cancelled": cancelled}

    def cancel_typing(self) -> bool:
        if self._typing:
            self._cancel = True
            return True
        return False

    # -- pointer ---------------------------------------------------------------

    async def move(self, dx: float, dy: float) -> None:
        await self._ensure()
        dx = max(-2000.0, min(2000.0, float(dx))) + self._rem_x
        dy = max(-2000.0, min(2000.0, float(dy))) + self._rem_y
        ix, iy = int(dx), int(dy)
        self._rem_x, self._rem_y = dx - ix, dy - iy
        events: list[tuple[int, int, int]] = []
        if ix:
            events.append((EV_REL, REL_X, ix))
        if iy:
            events.append((EV_REL, REL_Y, iy))
        if events:
            self.device.emit(events)

    async def scroll(self, dy: int = 0, dx: int = 0) -> None:
        await self._ensure()
        events: list[tuple[int, int, int]] = []
        dy = max(-20, min(20, int(dy)))
        dx = max(-20, min(20, int(dx)))
        if dy:
            events.append((EV_REL, REL_WHEEL, dy))
        if dx:
            events.append((EV_REL, REL_HWHEEL, dx))
        if events:
            self.device.emit(events)

    async def button(self, name: str, down: bool) -> None:
        code = BUTTONS.get(str(name).lower())
        if code is None:
            raise InputError(400, f"Unknown mouse button: {name}")
        await self._ensure()
        if down and code in self._held_buttons:
            return
        if not down and code not in self._held_buttons:
            return
        self.device.emit([(EV_KEY, code, 1 if down else 0)])
        if down:
            self._held_buttons.add(code)
        else:
            self._held_buttons.discard(code)

    async def click(self, name: str = "left") -> None:
        code = BUTTONS.get(str(name).lower())
        if code is None:
            raise InputError(400, f"Unknown mouse button: {name}")
        await self._ensure()
        self.device.emit([(EV_KEY, code, 1)])
        await asyncio.sleep(0.03)
        self.device.emit([(EV_KEY, code, 0)])
        self._held_buttons.discard(code)

    async def release_buttons(self) -> None:
        if self.device.is_open:
            try:
                self._release_all_sync()
            except InputError:
                self._held_buttons.clear()
