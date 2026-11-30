#!/usr/bin/env python3
"""Launch muse as a coordinator EM via a fail-closed rung ladder; bare `muse` is unchanged."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Mapping, NamedTuple, Optional

PROVIDER_ENV = "COORDINATOR_AGENT_PROVIDER"
CONTRIBUTOR_FLAG = "--contributor-mode"
DRY_RUN_FLAGS = frozenset({"--dry-run", "--print-config"})
FALLBACK_BINARIES = ("muse", "muse.exe", "muse.cmd")


class Resolution(NamedTuple):
    binary: Optional[str]
    rung: Optional[str]
    tried: tuple[str, ...]


def _muse_binaries() -> tuple[str, ...]:
    """host_registry's muse binaries from beside this script, else the engine tree, else the built-in names."""
    here = Path(__file__).resolve().parent
    for path in (here / "lib" / "host_registry.py", here.parents[1] / "coordinator_core" / "install" / "host_registry.py"):
        if not path.is_file():
            continue
        try:
            name = "muse_coordinator_host_registry"
            spec = importlib.util.spec_from_file_location(name, path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            return tuple(mod.spec("muse").binaries)
        except Exception:
            continue
    return FALLBACK_BINARIES


def _path_walk(binaries: tuple[str, ...], environ: Mapping[str, str], platform: str) -> Optional[str]:
    """PATH order, one directory at a time, bare name and PATHEXT names per directory; never shutil.which."""
    pathext = [e for e in environ.get("PATHEXT", "").split(os.pathsep) if e] if platform == "win32" else []
    for directory in environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        for name in binaries:
            candidates = [os.path.join(directory, name + ext) for ext in pathext]
            candidates.append(os.path.join(directory, name))
            for candidate in candidates:
                if os.path.isfile(candidate):
                    return candidate
    return None


def resolve_muse_binary(environ: Mapping[str, str], platform: str,
                        binaries: Optional[tuple[str, ...]] = None) -> Resolution:
    """Walk the rungs in order; the first existing file wins. `tried` names every rung visited."""
    names = _muse_binaries() if binaries is None else binaries
    tried: list[str] = []

    explicit = environ.get("MUSE_BIN", "")
    if explicit and os.path.isfile(explicit):
        return Resolution(explicit, "MUSE_BIN", tuple(tried))
    tried.append(f"MUSE_BIN env var ({explicit!r})" if explicit else "MUSE_BIN env var (unset)")

    found = _path_walk(names, environ, platform)
    if found:
        return Resolution(found, "PATH", tuple(tried))
    tried.append(f"PATH walk for {', '.join(names)}")

    if platform == "win32":
        local = environ.get("LOCALAPPDATA", "")
        target = os.path.join(local, "Programs", "muse", "muse.cmd") if local else ""
        if target and os.path.isfile(target):
            return Resolution(target, "LOCALAPPDATA", tuple(tried))
        tried.append(f"%LOCALAPPDATA%\\Programs\\muse\\muse.cmd ({target or 'LOCALAPPDATA unset'})")
    else:
        home = environ.get("HOME") or os.path.expanduser("~")
        target = os.path.join(home, ".local", "bin", "muse")
        if os.path.isfile(target):
            return Resolution(target, "~/.local/bin", tuple(tried))
        tried.append(f"~/.local/bin/muse ({target})")
    return Resolution(None, None, tuple(tried))


def strip_coordinator(argv: list[str]) -> list[str]:
    """Drop `--coordinator`. The real muse binary does not know that flag."""
    return [arg for arg in argv if arg != "--coordinator"]


def interactive_argv(binary: str, extra: list[str]) -> list[str]:
    """Force contributor mode off; a caller's own value is dropped, never stacked."""
    option_end = extra.index("--") if "--" in extra else len(extra)
    kept: list[str] = []
    skip = False
    for i, arg in enumerate(extra):
        if skip:
            skip = False
            continue
        if i < option_end and arg == CONTRIBUTOR_FLAG:
            skip = True
            continue
        if i < option_end and arg.startswith(CONTRIBUTOR_FLAG + "="):
            continue
        kept.append(arg)
    if kept[:1] == ["exec"]:
        return [binary, "exec", CONTRIBUTOR_FLAG, "off", *kept[1:]]
    return [binary, CONTRIBUTOR_FLAG, "off", *kept]


def env_delta(environ: Mapping[str, str]) -> dict[str, str]:
    """What `setdefault` would add."""
    return {} if PROVIDER_ENV in environ else {PROVIDER_ENV: "muse"}


def main(argv: Optional[list[str]] = None, environ: Optional[Mapping[str, str]] = None,
         platform: Optional[str] = None) -> int:
    args = strip_coordinator(list(sys.argv[1:] if argv is None else argv))
    env = os.environ if environ is None else environ
    plat = sys.platform if platform is None else platform
    dry = any(a in DRY_RUN_FLAGS for a in args)
    args = [a for a in args if a not in DRY_RUN_FLAGS]

    found = resolve_muse_binary(env, plat)
    if found.binary is None:
        print("muse-coordinator: no muse binary; rungs tried:\n  " + "\n  ".join(found.tried), file=sys.stderr)
        return 2
    command = interactive_argv(found.binary, args)
    delta = env_delta(env)
    if dry:
        print(json.dumps({"binary": found.binary, "rung": found.rung, "argv": command, "env_delta": delta}, indent=2))
        return 0
    os.environ.setdefault(PROVIDER_ENV, "muse")
    if plat == "win32":
        return subprocess.call(command)
    os.execv(command[0], command)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
