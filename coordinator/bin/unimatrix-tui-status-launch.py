#!/usr/bin/env python3
"""Run coordinator_core.tui_status for one host: `unimatrix-tui-status-launch.py <engine-root> <host>`.

The status-line command of agy and Grok runs from a cwd with no coordinator_core on sys.path and
may not carry a space or quote inside any argument (agy's Windows statusline runner splits a `-c`
one-liner), so the engine root rides in argv and is put on sys.path first.

An agy payload naming a conversation that `_unimatrix.session_role.classify` calls `agent` (a child
conversation) draws no line: one status line belongs to the EM conversation.
"""
from __future__ import annotations

import io
import json
import runpy
import sys
from pathlib import Path

TUI_STATUS_MODULE = "coordinator_core.tui_status"


def _draws_no_line(host: str, text: str) -> bool:
    """True only when `host` is agy and the payload's conversation has a readable store that `session_role.classify` calls `agent`; any read failure draws the line."""
    if host != "agy":
        return False
    try:
        payload = json.loads(text)
        bin_dir = str(Path(__file__).resolve().parent)
        if bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
        from _unimatrix import session_role

        if not isinstance(payload, dict):
            return False
        conversation = payload.get("conversation_id") or payload.get("conversationId") or payload.get("session_id")
        evidence = session_role.evidence_for("agy", {"conversationId": conversation})
        if evidence.get("gen_metadata_readable") is not True:
            return False
        return session_role.classify("agy", evidence) == "agent"
    except Exception:
        return False


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    usage = "usage: unimatrix-tui-status-launch.py <engine-root> <host>"
    if args[:1] in (["--help"], ["-h"]):
        print(usage)
        return 0
    if len(args) < 2:
        print(usage, file=sys.stderr)
        return 2
    sys.path.insert(0, args[0])
    if args[1] == "agy":
        raw = sys.stdin.buffer.read()
        if _draws_no_line("agy", raw.decode("utf-8", "replace")):
            sys.stdout.write("\n")
            return 0
        sys.stdin = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")
    sys.argv = [sys.argv[0], *args[1:]]
    runpy.run_module(TUI_STATUS_MODULE, run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
