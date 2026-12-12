#!/usr/bin/env python3
"""Fail-open launcher for the Vibe hooks.toml rows unimatrix-install generates.

argv: <target-script> [args...]. Runs the target with this interpreter, stdin and stdout passed
through, and exits with its status. A missing target writes one stderr line and exits 0, so a
hooks.toml row left pointing at a script a later install removed never turns a Vibe session red.
"""
import subprocess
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
    return subprocess.run([sys.executable, str(target), *argv[1:]],
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
