"""Where the `subscription-allowance` program is, and putting it in place.

The engine ships it prebuilt per platform; the installer copies it to `<settings home>/subscriptions/bin`, one address
that an engine update or a moved clone does not change. The scheduled job, the launchers and other tools use that copy.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

from coordinator_core import host_facts

NAME = "subscription-allowance"
PREBUILT = Path(__file__).resolve().parent / "prebuilt"

#: (sys.platform, machine) -> folder under `prebuilt/`.
TARGETS: dict[tuple[str, str], str] = {
    ("darwin", "arm64"): "aarch64-apple-darwin",
    ("darwin", "x86_64"): "x86_64-apple-darwin",
    ("linux", "x86_64"): "x86_64-unknown-linux-musl",
    ("win32", "amd64"): "x86_64-pc-windows-gnu",
    # external-constraint: Windows on Arm runs x64 programs itself.
    ("win32", "arm64"): "x86_64-pc-windows-gnu",
}


def files(target: str) -> tuple[str, ...]:
    """The program's files for one platform. Windows has a second one that opens no console window."""
    return (f"{NAME}.exe", f"{NAME}-w.exe") if "windows" in target else (NAME,)


def target_here() -> Optional[str]:
    return TARGETS.get((sys.platform, host_facts.machine().lower()))


def installed_dir() -> Path:
    from coordinator_core._settings_home import settings_home

    return settings_home() / "subscriptions" / "bin"


def find() -> Optional[Path]:
    """The installed program, else the engine's own prebuilt one, else None."""
    target = target_here()
    if target is None:
        return None
    name = files(target)[0]
    return next((p for p in (installed_dir() / name, PREBUILT / target / name) if p.is_file()), None)


def install() -> Optional[Path]:
    """Copy this platform's program into place when it differs; the program to schedule, or None on a platform
    without one. Raises OSError when a copy fails."""
    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.win_portability import is_executable

    target = target_here()
    if target is None:
        return None
    placed = [installed_dir() / name for name in files(target)]
    for dest in placed:
        want = (PREBUILT / target / dest.name).read_bytes()
        if dest.is_file() and dest.read_bytes() == want and is_executable(dest):
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        # external-constraint: macOS kills a program whose signed bytes were rewritten in place; a new file is safe.
        atomic_write_bytes(dest, want)
        dest.chmod(0o755)
    return placed[-1]
