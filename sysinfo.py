"""
rrkiosk.sysinfo - device facts for the BOOT record.

Every function is best effort: it returns None (never raises) when a value
can't be read, e.g. when the tests run on a PC instead of a Pi.
"""

import platform
import socket


def _read(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def serial():
    """Pi serial number from /proc/cpuinfo."""
    for line in (_read("/proc/cpuinfo") or "").splitlines():
        if line.lower().startswith("serial"):
            return line.split(":", 1)[-1].strip() or None
    return None


def os_name():
    """PRETTY_NAME from /etc/os-release, e.g. Raspbian GNU/Linux 12 (bookworm)."""
    for line in (_read("/etc/os-release") or "").splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip().strip('"') or None
    try:
        return platform.platform() or None
    except Exception:
        return None


def kernel():
    return platform.release() or None


def python():
    return platform.python_version()


def default_interface():
    """Name of the interface that carries the default route (Linux only)."""
    for line in (_read("/proc/net/route") or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) > 1 and parts[1] == "00000000":
            return parts[0]
    return None


def ip():
    """IP of the default route. A UDP connect sends no packets."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))     # TEST-NET-1: routed, never answered
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def mac():
    iface = default_interface()
    if not iface:
        return None
    value = (_read(f"/sys/class/net/{iface}/address") or "").strip()
    return value or None


def system_uptime():
    """Seconds since the OS booted, or None."""
    text = _read("/proc/uptime")
    try:
        return float(text.split()[0]) if text else None
    except (ValueError, IndexError):
        return None
