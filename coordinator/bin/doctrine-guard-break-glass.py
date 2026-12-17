#!/usr/bin/env python3
"""doctrine-guard-break-glass.py -- operator terminal script that sets the doctrine-surface guard level.

Default: warn, so a CLAUDE.md or rules edit proceeds with an advisory. `--restore` sets strict
(deny). `--status` prints both levels and writes nothing. Writes the two per-guard keys through
the machine-local kernel, the same path `machine-local set` takes. Agents cannot run it:
`block-doctrine-guard-lowering` denies the invocation in every agent session.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import sys
from pathlib import Path
from types import ModuleType

KEYS = (
    "coordinator.guard_level.guard-doctrine-surface-edits",
    "coordinator.guard_level.guard-doctrine-surface-bash-write",
)
_DEFAULT_LEVEL = "warn"
_MACHINE_LOCAL = Path(__file__).resolve().parent / "machine-local.py"


def _machine_local() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_machine_local_entry", _MACHINE_LOCAL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _read_level(ml: ModuleType, key: str) -> str:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = ml.main(["get", key])
    value = out.getvalue().strip()
    return value if rc == 0 and value else "unset (default warn)"


def _print_levels(ml: ModuleType) -> None:
    for key in KEYS:
        print("%s = %s" % (key, _read_level(ml, key)))


def main(argv: list[str] | None = None) -> int:
    """Set (default warn), restore (strict) or report the doctrine guard level; returns the exit code."""
    parser = argparse.ArgumentParser(
        prog="doctrine-guard-break-glass",
        description="Operator break-glass for the doctrine-surface guards (CLAUDE.md and rules files).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--restore", action="store_true", help="set the level back to strict (deny)")
    mode.add_argument("--status", action="store_true", help="print the current levels and write nothing")
    args = parser.parse_args(argv)

    ml = _machine_local()
    if args.status:
        _print_levels(ml)
        return 0

    level = "strict" if args.restore else _DEFAULT_LEVEL
    for key in KEYS:
        rc = ml.main(["set", key, level])
        if rc != 0:
            print("doctrine-guard-break-glass: failed to set %s (exit %d)" % (key, rc), file=sys.stderr)
            _print_levels(ml)
            return rc or 1
    print("Doctrine guard level is now: %s" % level)
    _print_levels(ml)
    print("Agents cannot run this script or set these keys; it is operator-only.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
