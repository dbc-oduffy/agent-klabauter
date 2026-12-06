"""`python -m coordinator_core.tui_status {agy,grok}`: one status line from a stdin JSON payload; always exits 0.

Host configs run `<settings-home>/bin/statusline <host>` instead; both format through `fields.canonical_line`.
"""
from __future__ import annotations

import json
import sys

from coordinator_core.tui_status import agy, grok
from coordinator_core.tui_status.fields import canonical_line

RENDERERS = {"agy": agy.line, "grok": grok.line}
# invariant: the host shows a line, never a traceback, when coordinator/bin/statusline.py cannot load.
UNLOADED_LINE = "status unavailable"


def main(argv: list[str]) -> int:
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    renderer = RENDERERS.get(argv[0]) if argv else None
    try:
        payload = json.loads(sys.stdin.read())
        text = renderer(payload) if renderer and isinstance(payload, dict) else canonical_line()
    except (ValueError, OSError, ImportError):
        try:
            text = canonical_line()
        except ImportError:
            text = UNLOADED_LINE
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
