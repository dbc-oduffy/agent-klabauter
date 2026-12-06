"""
coordinator_core.launchable -- resolve a script path into a launchable argv vector.

Launching a script by bare path -- passing a resolved script path as ``argv[0]`` with
no interpreter -- is a bash-ism written in Python syntax: it is shell-out-by-shebang,
and it only works because the POSIX exec loader reads ``#!``. Windows
``CreateProcess`` does not. Handing it a ``.js``/``.sh``/extension-less shebang script
by bare path raises::

    OSError: [WinError 193] %1 is not a valid Win32 application

100% of the time, under cmd.exe *and* under Git Bash alike -- the constraint is the OS
exec loader, not the calling shell. A mechanical bash->Python port converts the syntax
and preserves the POSIX assumption, so this defect class survives exactly the migration
meant to remove it.

The knowledge was previously local to ``coordinator_core.plugin_health.sentinel``'s
``_resolve_cli`` (and its ``_sh_argv`` sibling), which got it right while three other
ported launch sites did not. This module promotes it to one shared seam so the
constraint is encoded once instead of rediscovered per module.

Call sites become::

    run([*resolve_launchable(script), *args])

Resolution order (Windows only -- see the POSIX note below):
    1. ``<script>.cmd`` twin, if present. ``coordinator-content-repo/coordinator/bin/`` deliberately
       ships ``.cmd`` twins alongside its shebang scripts (see
       ``coordinator_core.install.substrate`` Step C10a-2) precisely because
       CreateProcess cannot exec a shebang. Prefer the twin when it exists: it is the
       substrate's own sanctioned Windows entry point and may carry setup the raw
       script does not.
    2. Shebang sniff -- read the script's first line and resolve its DECLARED
       interpreter (python/node), when readable and recognised. Catches
       transitional oracles whose CONTENT was ported (e.g. bash -> Python) before
       their filename caught up -- see ``_shebang_launcher``'s docstring.
    3. Interpreter prefix keyed on file extension (``.js`` -> node,
       ``.py`` -> this interpreter, ...) -- used when the file is unreadable/absent
       or its shebang is unrecognised.
    4. Bare path -- nothing better is known; let the failure be the caller's, loud.

Negative-spec:
    - **POSIX is bare-path, deliberately.** On POSIX the shebang line is authoritative
      and strictly more informative than our extension map: ``#!/usr/bin/env node
      --experimental-x``, or a ``.sh`` file carrying a ``#!/bin/zsh`` shebang, would
      both be mis-launched by a naive extension-keyed prefix. We only override the
      loader on the platform that has no loader to speak of. The Windows-only shebang
      sniff (tier 2) is a DIFFERENT mechanism from POSIX bare-path exec -- it reads the
      file ourselves rather than relying on the OS loader, and only for the small
      python/node vocabulary we recognise; anything else falls through to the
      extension map exactly as before.
    - **Never returns a shell-interpreter prefix.** A ``.sh``/``.bash`` target or a
      bash/sh-shebanged file resolves to its bare path; on Windows the loud
      WinError 193 is the caller's. Agent-klabauter launches no shell script.
    - Does NOT validate that the interpreter exists, that the script exists, or that
      the script is executable. It is a pure argv-shape function -- callers keep their
      own existence checks and their own error reporting.
    - Does NOT set creationflags / console-suppression. Orthogonal concern; see
      ``coordinator_core.write_guards.nudge_windows_subprocess_popup``.

Spec backlink: ``cross-repo/archive/2026-07-20-example-market-data-repo-em-engine-argv-vector-script-launch-windows.md``
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from typing import List, Optional

__all__ = ["resolve_launchable", "which_path_ordered"]

_INTERPRETER_BY_SUFFIX = {
    ".js": "node",
    ".cjs": "node",
    ".mjs": "node",
}


def _is_windows() -> bool:
    return os.name == "nt"


_SHEBANG_RE = re.compile(r"^#!\s*\S*[/\\](env\s+)?(?P<name>\S+)")


def _shebang_launcher(script_path: str) -> List[str]:
    """Sniff ``script_path``'s shebang line for its ACTUAL interpreter.

    Returns an argv prefix (``[interpreter]``), or ``[]`` when the file is
    unreadable, has no shebang, or names an interpreter we don't recognise.

    Windows ``CreateProcess`` can't honor a shebang directly (see module
    docstring) -- on POSIX this helper is never consulted, since the OS
    already does the honoring, more completely than we ever could. On
    Windows it is checked BEFORE the extension-keyed
    ``_INTERPRETER_BY_SUFFIX`` map: the DoE bash-clean-slate residual
    migration (``docs/plans/2026-07-16-bash-clean-slate-residual-migration.md``)
    ported several ``bin/*.sh`` oracles' CONTENT to Python before their
    filename caught up, leaving transitional ``.sh``-named files whose body
    is a Python script. Reading the shebang directly resolves the file's true interpreter
    regardless of what its extension claims.
    """
    try:
        with open(script_path, "r", encoding="utf-8", errors="replace") as fh:
            first_line = fh.readline()
    except OSError:
        return []
    m = _SHEBANG_RE.match(first_line)
    if not m:
        return []
    name = m.group("name")
    if "python" in name:
        return [sys.executable]
    if name == "node":
        return [shutil.which("node") or "node"]
    return []


def _interpreter_for(suffix: str) -> List[str]:
    if suffix == ".py":
        return [sys.executable]
    name = _INTERPRETER_BY_SUFFIX.get(suffix)
    if not name:
        return []
    return [shutil.which(name) or name]


def which_path_ordered(name: str, *, extensions: Optional[List[str]] = None) -> Optional[str]:
    if extensions is None:
        extensions = os.environ.get("PATHEXT", "").split(";") if _is_windows() else []
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        candidates = [os.path.join(directory, name + ext) for ext in extensions]
        candidates.append(os.path.join(directory, name))
        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate
    return None


def resolve_launchable(script_path: str) -> List[str]:
    script_path = os.fspath(script_path)

    if not os.path.isfile(script_path) and not script_path.endswith(".py"):
        suffixed = script_path + ".py"
        if os.path.isfile(suffixed):
            script_path = suffixed

    if not _is_windows():
        if (
            os.name != "nt"
            and script_path.endswith(".py")
            and os.path.isfile(script_path)
            and not os.access(script_path, os.X_OK)
        ):
            return [sys.executable, script_path]
        return [script_path]

    cmd_twin = script_path + ".cmd"
    if os.path.isfile(cmd_twin):
        return [cmd_twin]

    shebang_prefix = _shebang_launcher(script_path)
    if shebang_prefix:
        return [*shebang_prefix, script_path]

    prefix = _interpreter_for(os.path.splitext(script_path)[1].lower())
    return [*prefix, script_path]
