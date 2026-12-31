"""How a cloud session reaches the fleet: one box, over HTTPS, through the `unimatrix-https` program.

Active only when the environment names a door. Everything here reads the environment and nothing else; the program
(`crates/agent-klabauter-unimatrix-https`) does the carrying.
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

URL_ENV = "UNIMATRIX_CLOUD_DOOR_URL"
BOX_ENV = "UNIMATRIX_CLOUD_DOOR_BOX"
NAME_ENV = "UNIMATRIX_CLOUD_NAME"
VM_ENV = "UNIMATRIX_CLOUD_VM"
SESSION_ENV = "CLAUDE_CODE_REMOTE_SESSION_ID"


def _env(name) -> str:
    return (os.environ.get(name) or "").strip()


def vm() -> str:
    """This VM's short name; the same as `link.rs :: vm`. It outlives a restart of the VM."""
    session = _env(SESSION_ENV)
    return _env(VM_ENV) or (hashlib.sha256(session.encode()).hexdigest()[:8] if session else "")


def configured() -> bool:
    return bool(_env(URL_ENV) and _env(BOX_ENV) and _env(NAME_ENV) and vm())


def label() -> str:
    """The box name this session has in the fleet, else ''."""
    return f"{_env(NAME_ENV)}-{vm()}" if configured() else ""


def box() -> str:
    """The id of the box behind the door."""
    from _unimatrix.paths import box_id

    return box_id(_env(BOX_ENV))


def serves(host) -> bool:
    from _unimatrix.paths import box_id

    return configured() and box_id(host) == box()


def program() -> Path:
    from _unimatrix import paths

    return paths.settings_home() / "unimatrix" / "bin" / ("unimatrix-https.exe" if os.name == "nt" else "unimatrix-https")


def argv() -> list:
    """Stands for ssh's argv up to the remote command."""
    return [str(program()), "leg", box()]


def mirror_name(row) -> str:
    """The name the door may register for `row`: no dot, since the door puts this session's label behind one."""
    from _unimatrix import protocol

    return re.sub(r"[^A-Za-z0-9_-]+", "-", protocol.minted_name(row)).strip("-")
