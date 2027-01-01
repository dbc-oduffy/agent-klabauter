#!/usr/bin/env python3
"""Grok SessionStart hook: a session whose roster peer name is a Group EM seat name claims the seat."""
from __future__ import annotations

import os
import sys


def main(argv=None) -> int:
    del argv
    bin_dir = os.path.dirname(os.path.abspath(__file__))
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    try:
        from _unimatrix.adapters import grok
        return grok.session_start_main()
    except Exception:  # noqa: BLE001 - a session-start hook never fails the session
        return 0


if __name__ == "__main__":
    if sys.argv[1:2] in (["--help"], ["-h"]):
        print("usage: unimatrix-grok-session-claim.py [-h]\nGrok SessionStart hook: reads the hook payload on stdin")
        raise SystemExit(0)
    raise SystemExit(main())
