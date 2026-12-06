#!/usr/bin/env python3
"""Launch grok with the agent inbox held by this process. See grok-coordinator.py."""
import runpy
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    saved = sys.argv[:]
    if argv is not None:
        sys.argv[1:] = argv
    try:
        runpy.run_path(str(Path(__file__).with_name("grok-coordinator.py")), run_name="__main__")
    finally:
        sys.argv[:] = saved
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
