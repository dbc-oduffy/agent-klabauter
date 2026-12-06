"""coordinator_core.install.uninstall_hosts -- the full-remove leg that unwires every host.

Loads ``coordinator/bin/unimatrix-install.py`` by spec from the resolved engine root and runs its
``--uninstall`` entry in-process (codex, agy, grok, vibe and muse wiring, the host skill dirs and
the autolink login agent), then boots the autolink launchd agent out once more. A host that cannot
be unwired here is named with the exact ``unimatrix-install.py --uninstall`` command as
cannot-reverse-safely.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Optional

UNINSTALL_COMMAND = "unimatrix-install.py --uninstall"
_SCRIPT_RELPATH = Path("coordinator") / "bin" / "unimatrix-install.py"


def _cannot_reverse_safely(reason: str) -> None:
    print(f"cannot-reverse-safely: host wiring not removed ({reason}); run `{UNINSTALL_COMMAND}`", file=sys.stderr)
    print(f"cannot-reverse-safely: run `{UNINSTALL_COMMAND}`")


_LOGIN_AGENT_LABEL = "com.unimatrix.autolink"


def _remove_residual_host_surfaces() -> bool:
    """Remove the autolink LaunchAgent plist and agy's installed plugin tree without the installer.

    Runs when the engine root or ``unimatrix-install.py`` is unavailable, so those two surfaces are
    still reversed. Returns False when a removal failed. A plist is booted out first on macOS
    unless ``COORDINATOR_DISABLE_MACHINE_MUTATION=1``; a missing surface prints ``absent``.
    """
    ok = True
    plist = Path.home() / "Library" / "LaunchAgents" / f"{_LOGIN_AGENT_LABEL}.plist"
    gemini_tree = Path.home() / ".gemini" / "config" / "plugins" / "coordinator"
    try:
        if plist.is_symlink() or plist.exists():
            if sys.platform == "darwin" and os.environ.get("COORDINATOR_DISABLE_MACHINE_MUTATION") != "1":
                subprocess.run(
                    ["launchctl", "bootout", f"gui/{os.getuid()}/{_LOGIN_AGENT_LABEL}"],
                    capture_output=True, text=True, timeout=30,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            plist.unlink()
            print(f"login agent removed ({_LOGIN_AGENT_LABEL})")
        else:
            print(f"login agent absent ({_LOGIN_AGENT_LABEL})")
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"unwire_hosts: login agent removal failed: {exc}; run `{UNINSTALL_COMMAND}`", file=sys.stderr)
        ok = False
    try:
        if gemini_tree.is_symlink():
            gemini_tree.unlink()
            print(f"agy plugin tree removed {gemini_tree}")
        elif gemini_tree.is_dir():
            shutil.rmtree(gemini_tree)
            print(f"agy plugin tree removed {gemini_tree}")
        else:
            print("agy plugin tree absent")
    except OSError as exc:
        print(f"unwire_hosts: agy plugin tree removal failed: {exc}; run `{UNINSTALL_COMMAND}`", file=sys.stderr)
        ok = False
    return ok


def _engine_root() -> "tuple[Optional[Path], str]":
    override = os.environ.get("COORDINATOR_ENGINE_ROOT") or ""
    if override and Path(override).is_dir():
        return Path(override), "COORDINATOR_ENGINE_ROOT"
    from coordinator_core.install.engine_root_for_install import resolve_engine_root_for_install

    resolved = resolve_engine_root_for_install()
    if resolved.root is None:
        first = (resolved.remediation or "no engine root").splitlines()[0]
        return None, first
    return resolved.root, resolved.kind


def _load_installer(script: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("unimatrix_install_for_uninstall", script)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def unwire_hosts(*, mode: str = "full-remove") -> bool:
    """Unwire every host by running ``unimatrix-install.py --uninstall`` in-process, then remove the
    autolink login agent; True when nothing failed.

    An engine root or installer that cannot be loaded is not a failure: the exact command is printed
    as cannot-reverse-safely and the leg returns True so the uninstall continues. A nonzero
    ``--uninstall`` exit, or an exception from it, returns False naming the same command.
    """
    root, provenance = _engine_root()
    if root is None:
        _cannot_reverse_safely(provenance)
        return _remove_residual_host_surfaces()
    script = root / _SCRIPT_RELPATH
    if not script.is_file():
        _cannot_reverse_safely(f"{script} not found")
        return _remove_residual_host_surfaces()
    try:
        installer = _load_installer(script)
    except Exception as exc:
        _cannot_reverse_safely(f"{script} failed to load: {type(exc).__name__}: {exc}")
        return _remove_residual_host_surfaces()

    had_settings_home = "COORDINATOR_SETTINGS_HOME" in os.environ
    rc = 0
    try:
        rc = installer.main(["--uninstall"], out=sys.stdout)
    except Exception as exc:
        if type(exc).__name__ != "HostInstallRefused":
            print(f"unwire_hosts: `{UNINSTALL_COMMAND}` raised {type(exc).__name__}: {exc}; run `{UNINSTALL_COMMAND}`", file=sys.stderr)
            return False
        _cannot_reverse_safely(str(exc))
    finally:
        if not had_settings_home:
            os.environ.pop("COORDINATOR_SETTINGS_HOME", None)
    if rc != 0:
        print(f"unwire_hosts: `{UNINSTALL_COMMAND}` exited {rc}; fix what it reported, then run `{UNINSTALL_COMMAND}`", file=sys.stderr)
        return False

    try:
        print(f"login agent {installer.remove_login_agent()} (com.unimatrix.autolink)")
    except Exception as exc:
        print(f"unwire_hosts: login agent removal raised {type(exc).__name__}: {exc}; run `{UNINSTALL_COMMAND}`", file=sys.stderr)
        return False
    return True
