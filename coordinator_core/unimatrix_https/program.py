"""Where the prebuilt `unimatrix-https` is, and putting it in place.

Loaded by file path from `unimatrix-install.py`, which can run without the engine: standard library only.
"""

from __future__ import annotations

import os
import platform
import sys
import tempfile
from pathlib import Path
from typing import Optional

NAME = "unimatrix-https"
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


def file_name(target: str) -> str:
    return f"{NAME}.exe" if "windows" in target else NAME


def target_here() -> Optional[str]:
    return TARGETS.get((sys.platform, platform.machine().lower()))


def install(folder: Path, check: bool = False) -> Optional[Path]:
    """Copy this platform's program into `folder` when it differs; the path when it was, or with `check` would be,
    copied, else None."""
    target = target_here()
    source = PREBUILT / (target or "none") / file_name(target or "")
    if target is None or not source.is_file():
        return None
    dest, want = Path(folder) / source.name, source.read_bytes()
    if dest.is_file() and dest.read_bytes() == want and (os.name == "nt" or os.access(dest, os.X_OK)):
        return None
    if not check:
        dest.parent.mkdir(parents=True, exist_ok=True)
        # external-constraint: macOS kills a program whose signed bytes were rewritten in place; a new file is safe.
        fd, part = tempfile.mkstemp(dir=dest.parent, prefix=f".{NAME}-")
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(want)
            os.chmod(part, 0o755)
            os.replace(part, dest)
        except OSError:
            os.unlink(part)
            raise
    return dest
