#!/usr/bin/env python3
"""Coordinator launcher for a Claude EM session: claude-author plus the coordinator permission mode and effort.

`claude-coordinator` drops a leading `--coordinator`, adds `--dangerously-skip-permissions` when the handbrake is off
(`_launch_defaults.handbrake_off`) and `--permission-mode auto` otherwise, unless the caller chose a permission mode,
adds `--effort medium` to a new interactive session with no effort chosen, and returns claude-author's `main`. Claude-author owns plugin-dir resolution, `--dry-run`
and the launch (exec on POSIX, waited child on Windows), so claude stays a direct child
of the shell. Claude receives Unimatrix mail natively; no inbox parent is held here.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

SKIP_PERMISSIONS = "--dangerously-skip-permissions"
AUTO_APPROVE = ("--permission-mode", "auto")
_AUTHOR = Path(__file__).resolve().parent / "claude-author.py"


def _split_terminator(argv: list[str]) -> tuple[list[str], list[str]]:
    """Options before the first `--`, and `--` plus the positional tail (empty when absent)."""
    if "--" in argv:
        i = argv.index("--")
        return argv[:i], argv[i:]
    return argv, []


def strip_coordinator(argv: list[str]) -> list[str]:
    """Drop `--coordinator` from the options. The real claude binary does not know that flag; after `--` it is prompt text."""
    opts, tail = _split_terminator(argv)
    return [arg for arg in opts if arg != "--coordinator"] + tail


def coordinator_argv(argv: list[str]) -> list[str]:
    """Caller argv without `--coordinator`; the default permission and effort flags are added once, before any `--`."""
    opts, tail = _split_terminator(strip_coordinator(argv))
    permission = [] if _explicit_permission(opts) else [SKIP_PERMISSIONS] if _handbrake_off() else [*AUTO_APPROVE]
    return opts + permission + _effort_flags(opts) + tail


def _explicit_permission(args: list[str]) -> bool:
    """True when the caller passed `--permission-mode` (either form) or the skip flag itself."""
    return any(a in ("--permission-mode", SKIP_PERMISSIONS) or a.startswith("--permission-mode=") for a in args)


def _handbrake_off() -> bool:
    """The installer's handbrake answer; a copy of this file without `_launch_defaults.py` beside it reads as handbrake on."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        from _launch_defaults import handbrake_off
    except ImportError:
        return False
    return handbrake_off()


_KEEPS_EFFORT = frozenset({"--effort", "-r", "--resume", "-c", "--continue", "--from-pr", "-p", "--print"})


def _effort_flags(opts: list[str]) -> list[str]:
    """`--effort medium` for a new interactive session; none when the caller, the environment or the user's settings chose one."""
    if any(a.split("=", 1)[0] in _KEEPS_EFFORT for a in opts) or os.environ.get("CLAUDE_CODE_EFFORT_LEVEL"):
        return []
    try:
        from _launch_defaults import LAUNCH_EFFORT, identity_file

        settings = identity_file().with_name("settings.json")
        if settings.is_file() and '"effortLevel"' in settings.read_text(encoding="utf-8"):
            return []
    except (ImportError, OSError, ValueError):
        return []
    return ["--effort", LAUNCH_EFFORT]


def _load_author() -> ModuleType:
    spec = importlib.util.spec_from_file_location("claude_author", _AUTHOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv: list[str]) -> int:
    os.environ.pop("COORDINATOR_STATUS_BAR_OWNED", None)
    return _load_author().main(coordinator_argv(argv))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
