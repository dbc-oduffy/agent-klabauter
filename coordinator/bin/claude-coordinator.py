#!/usr/bin/env python3
"""Coordinator launcher for a Claude EM session: claude-author plus `--dangerously-skip-permissions`.

`claude-coordinator` drops a leading `--coordinator`, adds the permission-skip flag once
unless the caller passed `--permission-mode`, and returns claude-author's `main`. Claude-author owns plugin-dir resolution, `--dry-run`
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
    """Caller argv without `--coordinator`; the default skip flag is added once, before any `--`, unless the caller chose a permission mode."""
    opts, tail = _split_terminator(strip_coordinator(argv))
    if not _explicit_permission(opts):
        opts.append(SKIP_PERMISSIONS)
    return opts + tail


def _explicit_permission(args: list[str]) -> bool:
    """True when the caller passed `--permission-mode` (either form) or the skip flag itself."""
    return any(a in ("--permission-mode", SKIP_PERMISSIONS) or a.startswith("--permission-mode=") for a in args)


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
