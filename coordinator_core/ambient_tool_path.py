"""Child environment for CLIs that spawn gh and git under a PATH that may lack their directories.

A warm-served CLI inherits the server's PATH, not its caller's, so gh (and the credential
helper git invokes through it) can be missing from a PATH that works in the caller's shell.
`child_env` appends the standard install directories that exist on disk; the process's own
entries keep precedence. Existence checks only: no spawn.
"""
from __future__ import annotations

import ntpath
import os
import shutil
import sys
from typing import Mapping, Optional, Sequence


def standard_tool_dirs(
    platform: Optional[str] = None, environ: Optional[Mapping[str, str]] = None
) -> list[str]:
    """Candidate directories for gh and git on `platform`, existing or not, in lookup order."""
    plat = sys.platform if platform is None else platform
    env = os.environ if environ is None else environ
    home = env.get("HOME") or env.get("USERPROFILE") or ""
    if plat == "win32":
        dirs: list[str] = []
        for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
            base = env.get(var)
            if base:
                dirs += [
                    ntpath.join(base, "GitHub CLI"),
                    ntpath.join(base, "Git", "cmd"),
                    ntpath.join(base, "Git", "bin"),
                ]
        local = env.get("LOCALAPPDATA")
        if local:
            dirs.append(ntpath.join(local, "Programs", "GitHub CLI"))
        if home:
            dirs.append(ntpath.join(home, "scoop", "shims"))
        return dirs
    if plat == "darwin":
        dirs = ["/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin"]
    else:
        dirs = ["/usr/local/bin", "/usr/bin", "/home/linuxbrew/.linuxbrew/bin", "/snap/bin"]
    if home:
        dirs.append(f"{home}/.local/bin")
    return dirs


def _path_key(env: Mapping[str, str]) -> str:
    for key in env:
        if key.upper() == "PATH":
            return key
    return "PATH"


def augmented_path(
    environ: Optional[Mapping[str, str]] = None,
    candidates: Optional[Sequence[str]] = None,
    platform: Optional[str] = None,
) -> str:
    """The process PATH with each existing, not-yet-listed standard directory appended."""
    env = os.environ if environ is None else environ
    current = env.get(_path_key(env), "")
    entries = [e for e in current.split(os.pathsep) if e]
    seen = {os.path.normcase(os.path.normpath(e)) for e in entries}
    for directory in standard_tool_dirs(platform, env) if candidates is None else candidates:
        norm = os.path.normcase(os.path.normpath(directory))
        if norm not in seen and os.path.isdir(directory):
            entries.append(directory)
            seen.add(norm)
    return os.pathsep.join(entries)


def child_env(
    environ: Optional[Mapping[str, str]] = None,
    *,
    remote: bool = False,
    candidates: Optional[Sequence[str]] = None,
    platform: Optional[str] = None,
) -> dict[str, str]:
    """A copy of the environment with the augmented PATH; `remote` also disables credential prompts."""
    env = dict(os.environ if environ is None else environ)
    env[_path_key(env)] = augmented_path(env, candidates, platform)
    if remote:
        from coordinator_core.git.run import _NON_INTERACTIVE_CREDENTIALS

        env.update(_NON_INTERACTIVE_CREDENTIALS)
    return env


def resolve_argv(argv: Sequence[str], env: Mapping[str, str]) -> list[str]:
    """`argv` with its program resolved against `env`'s PATH; an unresolved program is left as given.

    external-constraint: Windows CreateProcess searches the parent's PATH, not the child's.
    """
    found = shutil.which(argv[0], path=env.get(_path_key(env)))
    return [found, *argv[1:]] if found else list(argv)
