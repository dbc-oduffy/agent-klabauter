"""Host facts spelled as ``platform`` spells them, without WMI on Windows.

On Windows ``platform`` is never imported: its first query goes through WMI.
"""

from __future__ import annotations

import os
import sys

_MACHINES = {0x8664: "AMD64", 0xAA64: "ARM64", 0x14C: "x86"}

_CLIENT_RELEASES = (
    ((10, 1, 0), "post11"), ((10, 0, 22000), "11"), ((6, 4, 0), "10"), ((6, 3, 0), "8.1"),
    ((6, 2, 0), "8"), ((6, 1, 0), "7"), ((6, 0, 0), "Vista"), ((5, 2, 3790), "XP64"),
    ((5, 2, 0), "XPMedia"), ((5, 1, 0), "XP"), ((5, 0, 0), "2000"),
)
_SERVER_RELEASES = (
    ((10, 1, 0), "post2025Server"), ((10, 0, 26100), "2025Server"),
    ((10, 0, 20348), "2022Server"), ((10, 0, 17763), "2019Server"),
    ((6, 4, 0), "2016Server"), ((6, 3, 0), "2012ServerR2"), ((6, 2, 0), "2012Server"),
    ((6, 1, 0), "2008ServerR2"), ((6, 0, 0), "2008Server"), ((5, 2, 0), "2003Server"),
    ((5, 0, 0), "2000Server"),
)
_VER_NT_WORKSTATION = 1


def system() -> str:
    """``platform.system()``."""
    if sys.platform != "win32":
        import platform

        return platform.system()
    return "Windows"


def node() -> str:
    """``platform.node()``; "" when the hostname cannot be read."""
    if sys.platform != "win32":
        import platform

        return platform.node()
    import socket

    try:
        return socket.gethostname()
    except OSError:
        return ""


def machine() -> str:
    """``platform.machine()``: the native architecture, even under emulation."""
    if sys.platform != "win32":
        import platform

        return platform.machine()
    return _MACHINES.get(_native_machine_code()) or (
        os.environ.get("PROCESSOR_ARCHITEW6432", "")
        or os.environ.get("PROCESSOR_ARCHITECTURE", "")
    )


def release() -> str:
    """``platform.release()``; "" when the Windows version cannot be read."""
    if sys.platform != "win32":
        import platform

        return platform.release()
    info = _rtl_version()
    if info is None:
        return ""
    major, minor, build, product_type = info
    table = _CLIENT_RELEASES if product_type == _VER_NT_WORKSTATION else _SERVER_RELEASES
    return next((name for low, name in table if low <= (major, minor, build)), "")


def version() -> str:
    """``platform.version()``; "" when the Windows version cannot be read."""
    if sys.platform != "win32":
        import platform

        return platform.version()
    info = _rtl_version()
    return "" if info is None else "%d.%d.%d" % info[:3]


def _native_machine_code() -> int | None:
    """IMAGE_FILE_MACHINE code of the host, or None when it cannot be asked."""
    import ctypes

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        current = kernel32.GetCurrentProcess
        current.restype = ctypes.c_void_p
        current.argtypes = []
        is_wow64 = kernel32.IsWow64Process2
        is_wow64.restype = ctypes.c_int
        is_wow64.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint16),
            ctypes.POINTER(ctypes.c_uint16),
        ]
        process, native = ctypes.c_uint16(), ctypes.c_uint16()
        if not is_wow64(current(), ctypes.byref(process), ctypes.byref(native)):
            return None
    except (OSError, AttributeError):
        return None
    return native.value


def _rtl_version() -> tuple[int, int, int, int] | None:
    """(major, minor, build, product type) from ntdll, unaffected by compatibility mode."""
    import ctypes

    class OSVersionInfoEx(ctypes.Structure):
        _fields_ = [
            ("size", ctypes.c_uint32),
            ("major", ctypes.c_uint32),
            ("minor", ctypes.c_uint32),
            ("build", ctypes.c_uint32),
            ("platform_id", ctypes.c_uint32),
            ("csd_version", ctypes.c_uint16 * 128),
            ("service_pack_major", ctypes.c_uint16),
            ("service_pack_minor", ctypes.c_uint16),
            ("suite_mask", ctypes.c_uint16),
            ("product_type", ctypes.c_uint8),
            ("reserved", ctypes.c_uint8),
        ]

    info = OSVersionInfoEx()
    info.size = ctypes.sizeof(info)
    try:
        get_version = ctypes.WinDLL("ntdll").RtlGetVersion
        get_version.restype = ctypes.c_long
        get_version.argtypes = [ctypes.POINTER(OSVersionInfoEx)]
        if get_version(ctypes.byref(info)) != 0:
            return None
    except (OSError, AttributeError):
        return None
    return info.major, info.minor, info.build, info.product_type
