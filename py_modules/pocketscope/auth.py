"""Authentication, settings persistence, session signing, and PIN rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aiohttp import web

from .launch_options import MAX_PRESETS, sanitize_presets, validate_preset_entry

_PIN_RE = re.compile(r"^\d{4}$")
_PBKDF2_ITERATIONS = 100_000


class SettingsStore:
    """Atomic 0600 JSON settings store for PocketScope."""

    def __init__(self, settings_dir: str | os.PathLike[str]) -> None:
        self.dir = Path(settings_dir)
        self.path = self.dir / "settings.json"
        self.data: dict[str, Any] = {}
        self.load()

    def _defaults(self) -> dict[str, Any]:
        return {
            "port": 8795,
            "token": secrets.token_urlsafe(32),
            "token_epoch": 1,
            "signing_key": secrets.token_hex(32),
            "pin_enabled": False,
            "pin_salt": "",
            "pin_hash": "",
            "selected_ip": "",
            "roots": [],
            "inhibit_sleep": True,
            "allow_seeding": False,
            "speed_limit_kbps": 0,
            "throttle_while_gaming": True,
            "throttle_limit_kbps": 5120,
            "show_hidden_files": False,
            "steamgriddb_api_key": "",
            "launch_presets": [],
            "check_updates": True,
        }

    def load(self) -> dict[str, Any]:
        """Load settings from disk, generating defaults on first run."""
        defaults = self._defaults()
        loaded: dict[str, Any] = {}
        dirty = not self.path.exists()
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    loaded = raw
                else:
                    dirty = True
            except (OSError, ValueError):
                dirty = True

        for key, default_val in defaults.items():
            if key not in loaded:
                loaded[key] = default_val
                dirty = True

        self.data = loaded
        if dirty:
            self.save()
        else:
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        return self.data

    def save(self) -> None:
        """Persist settings atomically with 0600 permissions."""
        self.dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".settings.", suffix=".tmp", dir=str(self.dir))
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    # Settings the PWA may read and change (never the token, keys or PIN hash).
    USER_SETTINGS: dict[str, tuple[type, int, int]] = {
        "inhibit_sleep": (bool, 0, 0),
        "allow_seeding": (bool, 0, 0),
        "speed_limit_kbps": (int, 0, 10_000_000),
        "throttle_while_gaming": (bool, 0, 0),
        "throttle_limit_kbps": (int, 64, 10_000_000),
        "show_hidden_files": (bool, 0, 0),
        "check_updates": (bool, 0, 0),
    }

    # Secrets the PWA may set or clear but never read back.
    SECRET_SETTINGS: dict[str, re.Pattern[str]] = {
        "steamgriddb_api_key": re.compile(r"^[A-Za-z0-9]{16,64}$"),
    }

    def user_settings(self) -> dict[str, Any]:
        out = {key: self.data.get(key, self._defaults()[key]) for key in self.USER_SETTINGS}
        for key in self.SECRET_SETTINGS:
            out[f"{key}_set"] = bool(self.data.get(key))
        return out

    @property
    def steamgriddb_api_key(self) -> str:
        return str(self.data.get("steamgriddb_api_key") or "")

    def update_user_settings(self, changes: dict[str, Any]) -> dict[str, Any]:
        """Validate and save a partial update of the user settings."""
        clean: dict[str, Any] = {}
        for key, val in changes.items():
            secret = self.SECRET_SETTINGS.get(key)
            if secret is not None:
                if not isinstance(val, str):
                    raise ValueError(f"{key} must be text")
                val = val.strip()
                if val and not secret.match(val):
                    raise ValueError("That doesn't look like a SteamGridDB API key")
                clean[key] = val
                continue
            spec = self.USER_SETTINGS.get(key)
            if spec is None:
                raise ValueError(f"Unknown setting: {key}")
            kind, lo, hi = spec
            if kind is bool:
                if not isinstance(val, bool):
                    raise ValueError(f"{key} must be true or false")
                clean[key] = val
            else:
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                    raise ValueError(f"{key} must be a number")
                num = int(val)
                if not lo <= num <= hi:
                    raise ValueError(f"{key} must be between {lo} and {hi}")
                clean[key] = num
        if clean:
            self.data.update(clean)
            self.save()
        return self.user_settings()

    @property
    def port(self) -> int:
        return int(self.data["port"])

    @property
    def token(self) -> str:
        return str(self.data["token"])

    @property
    def token_epoch(self) -> int:
        return int(self.data["token_epoch"])

    @property
    def signing_key(self) -> str:
        return str(self.data["signing_key"])

    @property
    def pin_enabled(self) -> bool:
        return bool(self.data["pin_enabled"])

    @property
    def selected_ip(self) -> str:
        return str(self.data.get("selected_ip", ""))

    def set_port(self, port: int) -> int:
        val = int(port)
        if not 1024 <= val <= 65535:
            raise ValueError("Port must be between 1024 and 65535")
        self.data["port"] = val
        self.save()
        return val

    def set_selected_ip(self, ip: str) -> str:
        self.data["selected_ip"] = str(ip).strip()
        self.save()
        return self.selected_ip

    def set_pin(self, enabled: bool, pin: str | None = None) -> None:
        enabled_bool = bool(enabled)
        if pin is not None and pin != "":
            if not _PIN_RE.match(pin):
                raise ValueError("PIN must be exactly 4 digits")
            salt = secrets.token_hex(16)
            digest = hashlib.pbkdf2_hmac(
                "sha256",
                pin.encode("utf-8"),
                bytes.fromhex(salt),
                _PBKDF2_ITERATIONS,
            ).hex()
            self.data["pin_salt"] = salt
            self.data["pin_hash"] = digest
        elif enabled_bool and not self.data.get("pin_hash"):
            raise ValueError("Set a 4-digit PIN before enabling PIN login")
        self.data["pin_enabled"] = enabled_bool
        self.save()

    def verify_pin(self, pin: str) -> bool:
        if not self.pin_enabled or not self.data.get("pin_hash") or not self.data.get("pin_salt"):
            return False
        if not _PIN_RE.match(pin or ""):
            return False
        salt = bytes.fromhex(str(self.data["pin_salt"]))
        expected = str(self.data["pin_hash"])
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            pin.encode("utf-8"),
            salt,
            _PBKDF2_ITERATIONS,
        ).hex()
        return hmac.compare_digest(actual, expected)

    def rotate_token(self) -> dict[str, Any]:
        self.data["token"] = secrets.token_urlsafe(32)
        self.data["token_epoch"] = int(self.data["token_epoch"]) + 1
        self.data["signing_key"] = secrets.token_hex(32)
        self.save()
        return {"token": self.token, "token_epoch": self.token_epoch}

    def launch_presets(self) -> list[dict[str, str]]:
        """Return validated custom launch-option presets."""
        return sanitize_presets(self.data.get("launch_presets", []))

    def add_launch_preset(self, label: str, value: str) -> list[dict[str, str]]:
        """Validate, append, and atomically persist a custom launch-option preset."""
        presets = self.launch_presets()
        if len(presets) >= MAX_PRESETS:
            raise ValueError(f"You can save up to {MAX_PRESETS} launch option presets")
        existing_ids = {p["id"] for p in presets}
        entry = validate_preset_entry(label, value)
        while entry["id"] in existing_ids:
            entry = validate_preset_entry(label, value)
        presets.append(entry)
        self.data["launch_presets"] = presets
        self.save()
        return presets

    def delete_launch_preset(self, preset_id: str) -> list[dict[str, str]]:
        """Remove a saved launch-option preset by id."""
        pid = str(preset_id or "").strip()
        presets = self.launch_presets()
        kept = [p for p in presets if p["id"] != pid]
        if len(kept) == len(presets):
            raise KeyError(pid)
        self.data["launch_presets"] = kept
        self.save()
        return kept


class SessionSigner:
    """Stateless HMAC-SHA256 session cookie signer bound to token_epoch."""

    @staticmethod
    def sign_session(signing_key: str, epoch: int) -> str:
        nonce = secrets.token_hex(16)
        payload = f"{int(epoch)}.{nonce}"
        mac = hmac.new(signing_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{payload}.{mac}"

    @staticmethod
    def verify_session(cookie_val: str | None, signing_key: str, current_epoch: int) -> bool:
        if not cookie_val or not signing_key:
            return False
        parts = cookie_val.split(".")
        if len(parts) != 3:
            return False
        epoch_str, nonce, mac = parts
        if not epoch_str.isdigit() or not nonce or not mac:
            return False
        if int(epoch_str) != int(current_epoch):
            return False
        payload = f"{epoch_str}.{nonce}"
        expected = hmac.new(signing_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(mac, expected)


class PinRateLimiter:
    """Per-IP sliding-window rate limiter for failed PIN attempts."""

    def __init__(self, max_attempts: int = 5, window_seconds: float = 60.0) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._failures: dict[str, list[float]] = defaultdict(list)

    def _prune(self, ip: str, now: float) -> list[float]:
        cutoff = now - self.window_seconds
        recent = [ts for ts in self._failures.get(ip, []) if ts > cutoff]
        if recent:
            self._failures[ip] = recent
        else:
            self._failures.pop(ip, None)
        return recent

    def check(self, ip: str, now: float | None = None) -> tuple[bool, int]:
        ts = time.monotonic() if now is None else now
        recent = self._prune(ip, ts)
        if len(recent) >= self.max_attempts:
            retry_after = max(1, int(self.window_seconds - (ts - recent[0])) + 1)
            return False, retry_after
        return True, 0

    def record_failure(self, ip: str, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        recent = self._prune(ip, ts)
        recent.append(ts)
        self._failures[ip] = recent

    def reset(self, ip: str) -> None:
        self._failures.pop(ip, None)


def is_same_origin(request: web.Request) -> bool:
    """Check Origin / Sec-Fetch-Site headers on mutating requests."""
    sec_fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
    if sec_fetch_site == "cross-site":
        return False
    origin = request.headers.get("Origin", "").strip()
    if origin:
        parsed = urlparse(origin)
        if not parsed.netloc:
            return False
        return parsed.netloc.lower() == request.host.lower()
    return True
