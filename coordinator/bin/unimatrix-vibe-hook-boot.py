#!/usr/bin/env python3
"""Fail-open launcher for the Vibe hooks.toml rows unimatrix-install generates.

argv: <target-script> [args...]. Runs the target with this interpreter, stdin and stdout passed
through, and exits with its status. A missing target writes one stderr line and exits 0, so a
hooks.toml row left pointing at a script a later install removed never turns a Vibe session red.
"""

from __future__ import annotations
import runpy
import sys
from pathlib import Path


def main(argv) -> int:
    """Run argv[0] with argv[1:] and return its exit status; 0 with one stderr line when argv[0] is absent."""
    if not argv:
        sys.stderr.write("unimatrix-vibe-hook-boot: no target script given; hook skipped\n")
        return 0
    target = Path(argv[0])
    if not target.is_file():
        sys.stderr.write(f"unimatrix-vibe-hook-boot: {target} is missing; hook skipped\n")
        return 0
    original_argv = sys.argv
    original_path = sys.path[:]
    sys.argv = [str(target), *argv[1:]]
    sys.path.insert(0, str(target.resolve().parent))
    try:
        runpy.run_path(str(target), run_name="__main__")
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(exc.code, file=sys.stderr)
        return 1
    finally:
        sys.argv = original_argv
        sys.path[:] = original_path
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
