#!/usr/bin/env python3
"""Coordinator launcher for a Claude EM session: claude-author plus `--dangerously-skip-permissions`.

`claude-coordinator` drops a leading `--coordinator`, adds the permission-skip flag once,
and returns claude-author's `main`. Claude-author owns plugin-dir resolution, `--dry-run`
and the launch (exec on POSIX, waited child on Windows), so claude stays a direct child
of the shell. Claude receives Unimatrix mail natively; no inbox parent is held here.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

SKIP_PERMISSIONS = "--dangerously-skip-permissions"
_AUTHOR = Path(__file__).resolve().parent / "claude-author.py"


def strip_coordinator(argv: list[str]) -> list[str]:
    """Drop `--coordinator`. The real claude binary does not know that flag."""
    return [arg for arg in argv if arg != "--coordinator"]


def coordinator_argv(argv: list[str]) -> list[str]:
    """Caller argv without `--coordinator`, carrying `--dangerously-skip-permissions` exactly once."""
    out = strip_coordinator(argv)
    if SKIP_PERMISSIONS not in out:
        out.append(SKIP_PERMISSIONS)
    return out


def _load_author() -> ModuleType:
    spec = importlib.util.spec_from_file_location("claude_author", _AUTHOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv: list[str]) -> int:
    return _load_author().main(coordinator_argv(argv))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
