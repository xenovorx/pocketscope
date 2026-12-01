"""Network interface discovery and IPv4 classification for PocketScope."""

from __future__ import annotations

import array
import fcntl
import ipaddress
import socket
import struct
import subprocess
from typing import Any

SIOCGIFCONF = 0x8912
_IFREQ_SIZE = 40  # Linux x86_64/aarch64 struct ifreq size


def classify_ipv4(ip: str) -> str:
    """Classify an IPv4 address into 'lan', 'tailscale', or 'other'."""
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError:
        return "other"
    if addr in ipaddress.IPv4Network("100.64.0.0/10"):
        return "tailscale"
    if addr.is_private and not addr.is_loopback and not addr.is_link_local:
        return "lan"
    return "other"


def _label_for(iface: str, ip: str, kind: str) -> str:
    tag = {"lan": "LAN", "tailscale": "Tailscale", "other": "Other"}.get(kind, "Other")
    return f"{tag}: {ip} ({iface})"


def _list_via_ioctl() -> list[tuple[str, str]]:
    """Enumerate active non-loopback IPv4 interfaces via SIOCGIFCONF."""
    max_bytes = 4096
    names = array.array("B", b"\0" * max_bytes)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        ifconf = struct.pack("iL", max_bytes, names.buffer_info()[0])
        res = fcntl.ioctl(sock.fileno(), SIOCGIFCONF, ifconf)
        out_bytes = struct.unpack("iL", res)[0]
    finally:
        sock.close()

    raw = names.tobytes()[:out_bytes]
    results: list[tuple[str, str]] = []
    for offset in range(0, len(raw), _IFREQ_SIZE):
        chunk = raw[offset : offset + _IFREQ_SIZE]
        if len(chunk) < _IFREQ_SIZE:
            break
        iface = chunk[:16].split(b"\0", 1)[0].decode("utf-8", errors="replace")
        family = struct.unpack_from("H", chunk, 16)[0]
        if family != socket.AF_INET:
            continue
        ip = socket.inet_ntoa(chunk[20:24])
        if ip.startswith("127."):
            continue
        results.append((iface, ip))
    return results


def _list_via_ip_cmd() -> list[tuple[str, str]]:
    """Fallback interface enumeration via `ip -4 -o addr show`."""
    try:
        proc = subprocess.run(
            ["ip", "-4", "-o", "addr", "show", "scope", "global"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except OSError:
        return []
    results: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if "inet" not in parts or len(parts) < 4:
            continue
        iface = parts[1]
        idx = parts.index("inet")
        if idx + 1 >= len(parts):
            continue
        ip = parts[idx + 1].split("/", 1)[0]
        if not ip.startswith("127."):
            results.append((iface, ip))
    return results


def list_interfaces() -> list[dict[str, Any]]:
    """Return sorted non-loopback IPv4 interfaces (LAN first, then Tailscale)."""
    raw = _list_via_ioctl()
    if not raw:
        raw = _list_via_ip_cmd()

    seen: set[str] = set()
    entries: list[dict[str, Any]] = []
    order = {"lan": 0, "tailscale": 1, "other": 2}
    for iface, ip in raw:
        if ip in seen:
            continue
        seen.add(ip)
        kind = classify_ipv4(ip)
        entries.append(
            {
                "ip": ip,
                "iface": iface,
                "kind": kind,
                "label": _label_for(iface, ip, kind),
            }
        )

    entries.sort(key=lambda item: (order.get(item["kind"], 9), item["iface"], item["ip"]))
    return entries
