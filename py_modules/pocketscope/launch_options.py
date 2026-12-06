"""Validation and preset helpers for Steam launch options."""

from __future__ import annotations

import re
import secrets
from typing import Any

MAX_LAUNCH_OPTIONS_LEN = 1024
MAX_PRESETS = 32
MAX_PRESET_LABEL_LEN = 48
MAX_PRESET_VALUE_LEN = 512

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_BARE_COMMAND_RE = re.compile(r"^%command%\s")
_PRESET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def validate_launch_options(
    raw: Any,
    *,
    allow_empty: bool = True,
    max_len: int = MAX_LAUNCH_OPTIONS_LEN,
) -> str:
    """Validate and normalize a Steam launch options string."""
    if not isinstance(raw, str):
        raise ValueError("Launch options must be text")
    val = raw.strip()
    if not val:
        if allow_empty:
            return ""
        raise ValueError("Launch options cannot be empty")
    if _CONTROL_RE.search(val):
        raise ValueError("Launch options contain unsupported control characters")
    if len(val) > max_len:
        raise ValueError(f"Launch options must be {max_len} characters or fewer")
    if val == "%command%" or _BARE_COMMAND_RE.match(val):
        raise ValueError(
            "Launch options cannot start with %command% (remove %command% when only passing game flags)"
        )
    return val


def validate_preset_entry(label: Any, value: Any, preset_id: Any = None) -> dict[str, str]:
    """Validate one saved launch-option preset entry."""
    if not isinstance(label, str):
        raise ValueError("Preset label must be text")
    clean_label = label.strip()
    if not clean_label:
        raise ValueError("Enter a label for the preset")
    if _CONTROL_RE.search(clean_label):
        raise ValueError("Preset label contains unsupported control characters")
    if len(clean_label) > MAX_PRESET_LABEL_LEN:
        raise ValueError(f"Preset label must be {MAX_PRESET_LABEL_LEN} characters or fewer")

    clean_value = validate_launch_options(value, allow_empty=False, max_len=MAX_PRESET_VALUE_LEN)

    if preset_id is None:
        clean_id = secrets.token_hex(6)
    elif isinstance(preset_id, str) and _PRESET_ID_RE.match(preset_id.strip()):
        clean_id = preset_id.strip()
    else:
        raise ValueError("Invalid preset id")

    return {"id": clean_id, "label": clean_label, "value": clean_value}


def sanitize_presets(raw: Any) -> list[dict[str, str]]:
    """Filter stored presets on load, skipping corrupt entries without failing."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if len(out) >= MAX_PRESETS:
            break
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not _PRESET_ID_RE.match(raw_id.strip()):
            continue
        try:
            entry = validate_preset_entry(item.get("label"), item.get("value"), raw_id)
        except ValueError:
            continue
        if entry["id"] in seen:
            continue
        seen.add(entry["id"])
        out.append(entry)
    return out
