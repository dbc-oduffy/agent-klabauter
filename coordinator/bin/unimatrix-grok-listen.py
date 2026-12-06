#!/usr/bin/env python3
"""Print agent mail for one Grok session. A monitor reads each line; nothing is typed."""
from __future__ import annotations

import os
import sys


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if len(argv) != 2 or argv[0] != "--session-id" or not argv[1]:
        sys.exit("usage: unimatrix-grok-listen.py --session-id <session-id>")
    bin_dir = os.path.dirname(os.path.abspath(__file__))
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    from _unimatrix.adapters.grok import serve_inbox

    serve_inbox(argv[1])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
