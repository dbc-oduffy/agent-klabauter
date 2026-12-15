#!/usr/bin/env python3
"""running-job-custody.py -- print whether this process is a Codex session child.

Usage: running-job-custody.py

Prints `NOT-A-CHILD` and exits 0, or `REFUSED session-child` and exits 2.
No arguments. Stdlib only; no coordinator_core import.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

_USAGE = "usage: running-job-custody.py"


def _session_detach():
    """lib/session_detach.py, loaded by path once."""
    mod = sys.modules.get("session_detach")
    if mod is not None:
        return mod
    path = Path(__file__).resolve().parent / "lib" / "session_detach.py"
    spec = importlib.util.spec_from_file_location("session_detach", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load session_detach from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return mod


def main(argv: list[str] | None = None, verdict=None) -> int:
    """Print one custody line and return 0 or 2.

    `verdict`, when set, is a zero-arg callable returning that line. Tests pass a
    proc_table through it. The default is custody_verdict(os.getpid()).
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv:
        print(_USAGE, file=sys.stderr)
        return 1
    line = verdict() if verdict is not None else _session_detach().custody_verdict(os.getpid())
    print(line)
    return 0 if line == "NOT-A-CHILD" else 2


if __name__ == "__main__":
    sys.exit(main())
