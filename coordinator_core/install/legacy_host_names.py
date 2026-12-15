"""The retired names of the host-session hook bridge; the one module that spells them.

An installed hooks config or script copy under an old name is stale: the installer rewrites the
config to the host names and retires the old scripts, and the forwarder self-heal retires any
old copy it finds beside the forwarders.
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

HOOK = "coordinator-external-session"
SCRIPT = HOOK + ".py"
TRIO = tuple(HOOK + extension for extension in (".py", ".cmd", ".ps1"))


def installed_trio(*directories) -> "list[Path]":
    """Every old-name script file present in `directories`."""
    return [directory / name for directory in map(Path, directories) for name in TRIO if (directory / name).is_file()]


def live_codex_sessions() -> int:
    """Count of registered Codex sessions whose host is not gone; any failure to tell counts as one.

    A Codex session started before a hooks.json rewrite may still run the old script path, so the
    old scripts are retired only when this is zero.
    """
    try:
        from coordinator_core.session import host_session_registry as registry

        return sum(1 for sid, row in registry.snapshot().items()
                   if row.get("provider") == "codex" and not row.get("ended_at") and not registry.host_gone(sid))
    except Exception:  # noqa: BLE001 -- unknown liveness keeps the old scripts
        return 1


def retire_installed_trio(directories: "Iterable[Path]", live_sessions: "int | None" = None) -> "tuple[str, list[Path]]":
    """Delete the old-name scripts in `directories` unless a live Codex session may still call them.

    Returns `("absent" | "kept" | "removed", paths)`: the files found, or the ones deleted.
    """
    found = installed_trio(*directories)
    if not found:
        return "absent", []
    if (live_codex_sessions() if live_sessions is None else live_sessions):
        return "kept", found
    removed = []
    for path in found:
        try:
            path.unlink()
            removed.append(path)
        except OSError:
            continue
    return "removed", removed
